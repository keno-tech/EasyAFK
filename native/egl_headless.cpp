// Pure-CPU headless EGL/GLES3 adapter for Tonic.
//
// The guest engine resolves eglGetDisplay / eglCreateWindowSurface through
// Tonic's symbol table. This shim routes those calls onto Mesa's surfaceless
// EGL platform so llvmpipe renders offscreen with no X11, Wayland, GPU
// device, or Vulkan loader. Host libEGL/libGLESv2 are loaded with dlopen and
// dlsym so nothing links a display server or Vulkan client at build time.

#include "egl_headless.h"

#include "egl_window.h"

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <dlfcn.h>
#include <limits>
#include <mutex>
#include <new>
#include <string>
#include <thread>
#include <unordered_map>
#include <vector>

namespace {

__attribute__((constructor, used)) void tonic_headless_egl_early_init() {
    // Set the software rendering environment once before main() starts any
    // threads; display selection itself never mutates process environment.
    ::setenv("LIBGL_ALWAYS_SOFTWARE", "1", 1);
}

using EGLBoolean = uint32_t;
using EGLDisplay = void*;
using EGLConfig = void*;
using EGLSurface = void*;
using EGLContext = void*;
using EGLint = int32_t;
using EGLenum = uint32_t;
using EGLNativeDisplayType = void*;
using EGLNativeWindowType = void*;

constexpr EGLBoolean kEglFalse = 0;
constexpr EGLBoolean kEglTrue = 1;
constexpr EGLint kEglNotInitialized = 0x3001;
constexpr EGLint kEglNone = 0x3038;
constexpr EGLint kEglSurfaceType = 0x3033;
constexpr EGLint kEglWindowBit = 0x0004;
constexpr EGLint kEglPbufferBit = 0x0001;
constexpr EGLint kEglWidth = 0x3057;
constexpr EGLint kEglHeight = 0x3056;
constexpr EGLenum kEglPlatformSurfacelessMesa = 0x31DD;

constexpr uint32_t kGlRgba = 0x1908;
constexpr uint32_t kGlUnsignedByte = 0x1401;
constexpr uint32_t kGlPackAlignment = 0x0D05;
constexpr uint32_t kGlFramebuffer = 0x8D40;
constexpr uint32_t kGlFramebufferBinding = 0x8CA6;
constexpr uint32_t kGlDrawFramebufferBinding = 0x8CA6;

using PFN_eglGetPlatformDisplay = void* (*)(EGLenum, void*, const void*);
using PFN_eglInitialize = EGLBoolean (*)(EGLDisplay, EGLint*, EGLint*);
using PFN_eglTerminate = EGLBoolean (*)(EGLDisplay);
using PFN_eglChooseConfig = EGLBoolean (*)(EGLDisplay, const EGLint*, EGLConfig*,
                                           EGLint, EGLint*);
using PFN_eglGetConfigAttrib = EGLBoolean (*)(EGLDisplay, EGLConfig, EGLint, EGLint*);
using PFN_eglGetConfigs = EGLBoolean (*)(EGLDisplay, EGLConfig*, EGLint, EGLint*);
using PFN_eglCreateContext = EGLContext (*)(EGLDisplay, EGLConfig, EGLContext,
                                            const EGLint*);
using PFN_eglDestroyContext = EGLBoolean (*)(EGLDisplay, EGLContext);
using PFN_eglCreateWindowSurface = EGLSurface (*)(EGLDisplay, EGLConfig,
                                                  EGLNativeWindowType,
                                                  const EGLint*);
using PFN_eglCreatePlatformWindowSurface =
    EGLSurface (*)(EGLDisplay, EGLConfig, void*, const void*);
using PFN_eglCreatePbufferSurface = EGLSurface (*)(EGLDisplay, EGLConfig,
                                                   const EGLint*);
using PFN_eglDestroySurface = EGLBoolean (*)(EGLDisplay, EGLSurface);
using PFN_eglMakeCurrent = EGLBoolean (*)(EGLDisplay, EGLSurface, EGLSurface,
                                          EGLContext);
using PFN_eglSwapBuffers = EGLBoolean (*)(EGLDisplay, EGLSurface);
using PFN_eglSwapInterval = EGLBoolean (*)(EGLDisplay, EGLint);
using PFN_eglGetError = EGLint (*)();
using PFN_eglQuerySurface = EGLBoolean (*)(EGLDisplay, EGLSurface, EGLint, EGLint*);
using PFN_eglQueryString = const char* (*)(EGLDisplay, EGLint);
using PFN_eglBindAPI = EGLBoolean (*)(EGLenum);
using PFN_eglQueryAPI = EGLenum (*)();
using PFN_eglGetCurrentContext = EGLContext (*)();
using PFN_eglGetCurrentDisplay = EGLDisplay (*)();
using PFN_eglGetCurrentSurface = EGLSurface (*)(EGLint);
using PFN_eglGetProcAddress = void* (*)(const char*);
using PFN_eglReleaseThread = EGLBoolean (*)();

using PFN_glBindFramebuffer = void (*)(uint32_t, uint32_t);
using PFN_glGetIntegerv = void (*)(uint32_t, int32_t*);
using PFN_glPixelStorei = void (*)(uint32_t, int32_t);
using PFN_glFinish = void (*)();
using PFN_glReadPixels = void (*)(int32_t, int32_t, int32_t, int32_t, uint32_t,
                                  uint32_t, void*);
using PFN_glGetError = uint32_t (*)();
using PFN_glDrawArrays = void (*)(uint32_t, int32_t, int32_t);
using PFN_glDrawElements = void (*)(uint32_t, int32_t, uint32_t, const void*);
using PFN_glDrawArraysInstanced = void (*)(uint32_t, int32_t, int32_t, int32_t);
using PFN_glDrawElementsInstanced =
    void (*)(uint32_t, int32_t, uint32_t, const void*, int32_t);
using PFN_glDrawRangeElements =
    void (*)(uint32_t, uint32_t, uint32_t, int32_t, uint32_t, const void*);
using PFN_glViewport = void (*)(int32_t, int32_t, int32_t, int32_t);
using PFN_glScissor = void (*)(int32_t, int32_t, int32_t, int32_t);

template <typename Fn>
void* fn_to_void(Fn fn) {
    static_assert(sizeof(Fn) == sizeof(void*), "function pointer size mismatch");
    void* out = nullptr;
    std::memcpy(&out, &fn, sizeof(out));
    return out;
}

template <typename Fn>
bool symbol_to_fn(void* sym, Fn& out) {
    static_assert(sizeof(Fn) == sizeof(void*), "function pointer size mismatch");
    std::memcpy(&out, &sym, sizeof(out));
    return true;
}

template <typename Fn>
bool load_symbol(void* handle, const char* name, Fn& out) {
    ::dlerror();
    void* sym = ::dlsym(handle, name);
    if (sym == nullptr) {
        return false;
    }
    return symbol_to_fn(sym, out);
}

struct HostApi {
    bool loaded = false;
    void* egl_handle = nullptr;
    void* gles_handle = nullptr;

    PFN_eglGetPlatformDisplay get_platform_display = nullptr;
    PFN_eglInitialize initialize = nullptr;
    PFN_eglTerminate terminate = nullptr;
    PFN_eglChooseConfig choose_config = nullptr;
    PFN_eglGetConfigAttrib get_config_attrib = nullptr;
    PFN_eglGetConfigs get_configs = nullptr;
    PFN_eglCreateContext create_context = nullptr;
    PFN_eglDestroyContext destroy_context = nullptr;
    PFN_eglCreateWindowSurface create_window_surface = nullptr;
    PFN_eglCreatePlatformWindowSurface create_platform_window_surface = nullptr;
    PFN_eglCreatePbufferSurface create_pbuffer_surface = nullptr;
    PFN_eglDestroySurface destroy_surface = nullptr;
    PFN_eglMakeCurrent make_current = nullptr;
    PFN_eglSwapBuffers swap_buffers = nullptr;
    PFN_eglSwapInterval swap_interval = nullptr;
    PFN_eglGetError get_error = nullptr;
    PFN_eglQuerySurface query_surface = nullptr;
    PFN_eglQueryString query_string = nullptr;
    PFN_eglBindAPI bind_api = nullptr;
    PFN_eglQueryAPI query_api = nullptr;
    PFN_eglGetCurrentContext get_current_context = nullptr;
    PFN_eglGetCurrentDisplay get_current_display = nullptr;
    PFN_eglGetCurrentSurface get_current_surface = nullptr;
    PFN_eglGetProcAddress get_proc_address = nullptr;
    PFN_eglReleaseThread release_thread = nullptr;

    PFN_glBindFramebuffer gl_bind_framebuffer = nullptr;
    PFN_glGetIntegerv gl_get_integer_v = nullptr;
    PFN_glPixelStorei gl_pixel_store_i = nullptr;
    PFN_glFinish gl_finish = nullptr;
    PFN_glReadPixels gl_read_pixels = nullptr;
    PFN_glGetError gl_get_error = nullptr;
    PFN_glDrawArrays gl_draw_arrays = nullptr;
    PFN_glDrawElements gl_draw_elements = nullptr;
    PFN_glDrawArraysInstanced gl_draw_arrays_instanced = nullptr;
    PFN_glDrawElementsInstanced gl_draw_elements_instanced = nullptr;
    PFN_glDrawRangeElements gl_draw_range_elements = nullptr;
    PFN_glViewport gl_viewport = nullptr;
    PFN_glScissor gl_scissor = nullptr;
};

HostApi g_host;
std::once_flag g_host_once;
std::atomic<int> g_env_mode{TONIC_GRAPHICS_MODE_MINIMAL};
std::atomic<int> g_env_applied_mode{-1};
std::mutex g_env_mutex;
std::atomic<bool> g_windowed_allowed{false};
std::atomic<int> g_selected_display_backend{TONIC_WINDOW_BACKEND_NONE};
std::mutex g_window_mutex;
tonic_window::HostWindow g_host_window;
EGLDisplay g_window_egl_display = nullptr;
std::mutex g_callback_mutex;
TonicFrameCallback g_frame_callback = nullptr;
void* g_frame_callback_user = nullptr;

thread_local char g_last_error[256] = "";

void set_error(const char* message) {
    std::snprintf(g_last_error, sizeof(g_last_error), "%s",
                  message != nullptr ? message : "");
}

void set_error_code(const char* prefix, int code) {
    std::snprintf(g_last_error, sizeof(g_last_error), "%s (0x%x)", prefix,
                  static_cast<unsigned>(code));
}

struct OriginalEnvironment {
    bool have_display = false;
    std::string display;
    bool have_wayland = false;
    std::string wayland;
    bool have_egl_platform = false;
    std::string egl_platform;
    bool mode_has_display = false;
};

const OriginalEnvironment& original_environment() {
    static OriginalEnvironment env;
    static std::once_flag once;
    std::call_once(once, [] {
        if (const char* value = ::getenv("DISPLAY"); value != nullptr) {
            env.have_display = true;
            env.display = value;
        }
        if (const char* value = ::getenv("WAYLAND_DISPLAY"); value != nullptr) {
            env.have_wayland = true;
            env.wayland = value;
        }
        if (const char* value = ::getenv("EGL_PLATFORM"); value != nullptr) {
            env.have_egl_platform = true;
            env.egl_platform = value;
        }
        const bool display_nonempty =
            env.have_display && !env.display.empty();
        const bool wayland_nonempty =
            env.have_wayland && !env.wayland.empty();
        env.mode_has_display = display_nonempty || wayland_nonempty;
    });
    return env;
}

void apply_environment(int mode) {
    const OriginalEnvironment& env = original_environment();
    const bool windowed_mode =
        mode == TONIC_GRAPHICS_MODE_CPU_RENDER && env.mode_has_display;
    g_windowed_allowed.store(windowed_mode, std::memory_order_release);
}

void ensure_environment() {
    const int mode = g_env_mode.load(std::memory_order_acquire);
    if (g_env_applied_mode.load(std::memory_order_acquire) == mode) {
        return;
    }
    std::lock_guard<std::mutex> lock(g_env_mutex);
    if (g_env_applied_mode.load(std::memory_order_relaxed) == mode) {
        return;
    }
    apply_environment(mode);
    g_env_applied_mode.store(mode, std::memory_order_release);
}

void set_mode_environment(int mode) {
    std::lock_guard<std::mutex> lock(g_env_mutex);
    apply_environment(mode);
    g_env_applied_mode.store(mode, std::memory_order_release);
}

void invoke_frame_callback() {
    TonicFrameCallback callback = nullptr;
    void* user = nullptr;
    {
        std::lock_guard<std::mutex> lock(g_callback_mutex);
        callback = g_frame_callback;
        user = g_frame_callback_user;
    }
    if (callback != nullptr) {
        callback(user);
    }
}

void load_host() {
    g_host.egl_handle = ::dlopen("libEGL.so.1", RTLD_NOW | RTLD_LOCAL);
    if (g_host.egl_handle == nullptr) {
        const char* err = ::dlerror();
        char msg[256];
        std::snprintf(msg, sizeof(msg), "dlopen(libEGL.so.1) failed: %s",
                      err != nullptr ? err : "unknown error");
        set_error(msg);
        return;
    }
    g_host.gles_handle = ::dlopen("libGLESv2.so.2", RTLD_NOW | RTLD_LOCAL);
    if (g_host.gles_handle == nullptr) {
        const char* err = ::dlerror();
        char msg[256];
        std::snprintf(msg, sizeof(msg), "dlopen(libGLESv2.so.2) failed: %s",
                      err != nullptr ? err : "unknown error");
        set_error(msg);
        return;
    }

    bool ok = true;
    auto require_egl = [&](const char* name, auto& out) {
        if (!load_symbol(g_host.egl_handle, name, out)) {
            char msg[256];
            std::snprintf(msg, sizeof(msg), "missing host EGL symbol %s", name);
            set_error(msg);
            ok = false;
            return false;
        }
        return true;
    };

    if (!load_symbol(g_host.egl_handle, "eglGetPlatformDisplay",
                     g_host.get_platform_display) &&
        !load_symbol(g_host.egl_handle, "eglGetPlatformDisplayEXT",
                     g_host.get_platform_display)) {
        set_error("missing host EGL symbol eglGetPlatformDisplay");
        ok = false;
    }
    require_egl("eglInitialize", g_host.initialize);
    require_egl("eglTerminate", g_host.terminate);
    require_egl("eglChooseConfig", g_host.choose_config);
    require_egl("eglGetConfigAttrib", g_host.get_config_attrib);
    require_egl("eglCreateContext", g_host.create_context);
    require_egl("eglDestroyContext", g_host.destroy_context);
    require_egl("eglCreateWindowSurface", g_host.create_window_surface);
    if (!load_symbol(g_host.egl_handle, "eglCreatePlatformWindowSurface",
                     g_host.create_platform_window_surface)) {
        load_symbol(g_host.egl_handle, "eglCreatePlatformWindowSurfaceEXT",
                    g_host.create_platform_window_surface);
    }
    require_egl("eglCreatePbufferSurface", g_host.create_pbuffer_surface);
    require_egl("eglDestroySurface", g_host.destroy_surface);
    require_egl("eglMakeCurrent", g_host.make_current);
    require_egl("eglSwapBuffers", g_host.swap_buffers);
    require_egl("eglGetError", g_host.get_error);
    require_egl("eglQuerySurface", g_host.query_surface);
    require_egl("eglBindAPI", g_host.bind_api);
    require_egl("eglGetProcAddress", g_host.get_proc_address);

    load_symbol(g_host.egl_handle, "eglGetConfigs", g_host.get_configs);
    load_symbol(g_host.egl_handle, "eglSwapInterval", g_host.swap_interval);
    load_symbol(g_host.egl_handle, "eglQueryString", g_host.query_string);
    load_symbol(g_host.egl_handle, "eglQueryAPI", g_host.query_api);
    load_symbol(g_host.egl_handle, "eglGetCurrentContext",
                g_host.get_current_context);
    load_symbol(g_host.egl_handle, "eglGetCurrentDisplay",
                g_host.get_current_display);
    load_symbol(g_host.egl_handle, "eglGetCurrentSurface",
                g_host.get_current_surface);
    load_symbol(g_host.egl_handle, "eglReleaseThread", g_host.release_thread);

    if (!ok) {
        return;
    }

    auto require_gl = [&](const char* name, auto& out) {
        if (load_symbol(g_host.gles_handle, name, out)) {
            return true;
        }
        if (g_host.get_proc_address != nullptr) {
            void* sym = g_host.get_proc_address(name);
            if (sym != nullptr) {
                return symbol_to_fn(sym, out);
            }
        }
        char msg[256];
        std::snprintf(msg, sizeof(msg), "missing host GLES symbol %s", name);
        set_error(msg);
        ok = false;
        return false;
    };
    require_gl("glBindFramebuffer", g_host.gl_bind_framebuffer);
    require_gl("glGetIntegerv", g_host.gl_get_integer_v);
    require_gl("glPixelStorei", g_host.gl_pixel_store_i);
    require_gl("glFinish", g_host.gl_finish);
    require_gl("glReadPixels", g_host.gl_read_pixels);
    require_gl("glGetError", g_host.gl_get_error);
    require_gl("glDrawArrays", g_host.gl_draw_arrays);
    require_gl("glDrawElements", g_host.gl_draw_elements);
    require_gl("glDrawArraysInstanced", g_host.gl_draw_arrays_instanced);
    require_gl("glDrawElementsInstanced", g_host.gl_draw_elements_instanced);
    require_gl("glDrawRangeElements", g_host.gl_draw_range_elements);
    require_gl("glViewport", g_host.gl_viewport);
    require_gl("glScissor", g_host.gl_scissor);

    if (ok) {
        g_host.loaded = true;
    }
}

bool ensure_host() {
    ensure_environment();
    std::call_once(g_host_once, load_host);
    return g_host.loaded;
}

struct SurfaceRecord {
    EGLSurface host_surface = nullptr;
    int mode = TONIC_GRAPHICS_MODE_MINIMAL;
    int target_width = 0;
    int target_height = 0;
    int actual_width = 0;
    int actual_height = 0;
    int virtual_width = 0;
    int virtual_height = 0;
    bool window_mapped = false;
    bool os_window = false;
};

std::mutex g_state_mutex;
int g_mode = TONIC_GRAPHICS_MODE_MINIMAL;
int g_virtual_width = TONIC_HEADLESS_DEFAULT_WIDTH;
int g_virtual_height = TONIC_HEADLESS_DEFAULT_HEIGHT;
int g_target_width = TONIC_HEADLESS_MINIMAL_TARGET_SIZE;
int g_target_height = TONIC_HEADLESS_MINIMAL_TARGET_SIZE;
bool g_skip_swaps = true;
int g_host_window_width = 0;
int g_host_window_height = 0;
uint64_t g_swap_requests = 0;
uint64_t g_swaps_performed = 0;
uint64_t g_swaps_skipped = 0;
std::unordered_map<void*, SurfaceRecord*> g_surfaces;
std::unordered_map<void*, SurfaceRecord*> g_host_surfaces;
thread_local void* t_current_draw = nullptr;

std::atomic<int> g_draw_skip_mode{TONIC_DRAW_SKIP_OFF};
std::atomic<int> g_draw_skip_n{1};
std::atomic<uint64_t> g_draw_calls{0};
std::atomic<uint64_t> g_draws_performed{0};
std::atomic<uint64_t> g_draws_skipped{0};

std::atomic<int> g_target_fps{5};
std::mutex g_pace_mutex;
bool g_pace_active = false;
std::chrono::steady_clock::time_point g_pace_next{};

/// Native frame pacing for the swap path. Sleeping here throttles only the
/// render thread calling eglSwapBuffers; it never sleeps inside ALooper_poll
/// or the looper housekeeping path, so wakeups, DID_LOG_IN,
/// HOME_PAGE_INTERACTIVE and Game.launch delivery are not delayed.
void pace_frame() {
    const int fps = g_target_fps.load(std::memory_order_relaxed);
    if (fps <= 0) {
        return;
    }
    const auto period = std::chrono::nanoseconds(1000000000LL / fps);
    std::chrono::steady_clock::time_point deadline;
    {
        std::lock_guard<std::mutex> lock(g_pace_mutex);
        const auto now = std::chrono::steady_clock::now();
        if (!g_pace_active) {
            g_pace_active = true;
            g_pace_next = now + period;
            return;
        }
        deadline = g_pace_next;
        if (now >= deadline) {
            g_pace_next = now + period;
            return;
        }
        g_pace_next = deadline + period;
    }
    std::this_thread::sleep_until(deadline);
}

bool should_skip_draw() {
    const uint64_t call = g_draw_calls.fetch_add(1, std::memory_order_relaxed) + 1;
    const int mode = g_draw_skip_mode.load(std::memory_order_relaxed);
    bool skip = false;
    if (mode == TONIC_DRAW_SKIP_ALL) {
        skip = true;
    } else if (mode == TONIC_DRAW_SKIP_EVERY_N) {
        const int n = g_draw_skip_n.load(std::memory_order_relaxed);
        skip = n >= 2 && ((call - 1) % static_cast<uint64_t>(n)) != 0;
    }
    if (skip) {
        g_draws_skipped.fetch_add(1, std::memory_order_relaxed);
    } else {
        g_draws_performed.fetch_add(1, std::memory_order_relaxed);
    }
    return skip;
}

int32_t scale_dimension(int32_t value, int32_t virtual_dim, int32_t target_dim) {
    const int64_t scaled =
        (static_cast<int64_t>(value) * static_cast<int64_t>(target_dim)) /
        static_cast<int64_t>(virtual_dim);
    const int64_t clamped = std::clamp<int64_t>(
        scaled,
        std::numeric_limits<int32_t>::min(),
        std::numeric_limits<int32_t>::max());
    return static_cast<int32_t>(clamped);
}

/// Scale a default-framebuffer `glViewport` / `glScissor` rect from the
/// virtual viewport to the downscaled render target. Offscreen FBOs keep their
/// own coordinate space and pass through untouched.
bool scale_default_framebuffer_rect(int32_t& x, int32_t& y, int32_t& width,
                                    int32_t& height) {
    int virtual_width = 0;
    int virtual_height = 0;
    int target_width = 0;
    int target_height = 0;
    {
        std::lock_guard<std::mutex> lock(g_state_mutex);
        virtual_width = g_virtual_width;
        virtual_height = g_virtual_height;
        target_width = g_target_width;
        target_height = g_target_height;
    }
    if (virtual_width <= 0 || virtual_height <= 0 || target_width <= 0 ||
        target_height <= 0) {
        return false;
    }
    if (target_width == virtual_width && target_height == virtual_height) {
        return false;
    }
    if (g_host.gl_get_integer_v == nullptr) {
        return false;
    }
    int32_t binding = -1;
    g_host.gl_get_integer_v(kGlDrawFramebufferBinding, &binding);
    if (binding != 0) {
        return false;
    }
    const int32_t original_width = width;
    const int32_t original_height = height;
    x = scale_dimension(x, virtual_width, target_width);
    y = scale_dimension(y, virtual_height, target_height);
    width = scale_dimension(width, virtual_width, target_width);
    height = scale_dimension(height, virtual_height, target_height);
    if (original_width > 0 && width < 1) {
        width = 1;
    }
    if (original_height > 0 && height < 1) {
        height = 1;
    }
    return true;
}

EGLSurface register_surface(EGLSurface host_surface, int mode, int target_width,
                            int target_height, int actual_width,
                            int actual_height, int virtual_width,
                            int virtual_height, bool window_mapped,
                            bool os_window) {
    auto* rec = new (std::nothrow) SurfaceRecord();
    if (rec == nullptr) {
        set_error("out of memory creating headless surface record");
        return nullptr;
    }
    rec->host_surface = host_surface;
    rec->mode = mode;
    rec->target_width = target_width;
    rec->target_height = target_height;
    rec->actual_width = actual_width > 0 ? actual_width : target_width;
    rec->actual_height = actual_height > 0 ? actual_height : target_height;
    rec->virtual_width = virtual_width;
    rec->virtual_height = virtual_height;
    rec->window_mapped = window_mapped;
    rec->os_window = os_window;
    void* handle = static_cast<void*>(rec);
    {
        std::lock_guard<std::mutex> lock(g_state_mutex);
        g_surfaces[handle] = rec;
        g_host_surfaces[host_surface] = rec;
    }
    return handle;
}

}  // namespace

extern "C" {

EGLDisplay eglGetDisplay(EGLNativeDisplayType display_id);
EGLDisplay eglGetPlatformDisplay(EGLenum platform, void* native_display,
                                 const void* attrib_list);
void glDrawArrays(uint32_t mode, int32_t first, int32_t count);
void glDrawElements(uint32_t mode, int32_t count, uint32_t type,
                    const void* indices);
void glDrawArraysInstanced(uint32_t mode, int32_t first, int32_t count,
                           int32_t instancecount);
void glDrawElementsInstanced(uint32_t mode, int32_t count, uint32_t type,
                             const void* indices, int32_t instancecount);
void glDrawRangeElements(uint32_t mode, uint32_t start, uint32_t end,
                         int32_t count, uint32_t type, const void* indices);
void glViewport(int32_t x, int32_t y, int32_t width, int32_t height);
void glScissor(int32_t x, int32_t y, int32_t width, int32_t height);
EGLDisplay eglGetPlatformDisplayEXT(EGLenum platform, void* native_display,
                                    const void* attrib_list);
EGLBoolean eglInitialize(EGLDisplay display, EGLint* major, EGLint* minor);
EGLBoolean eglTerminate(EGLDisplay display);
EGLBoolean eglChooseConfig(EGLDisplay display, const EGLint* attrib_list,
                           EGLConfig* configs, EGLint config_size,
                           EGLint* num_config);
EGLBoolean eglGetConfigAttrib(EGLDisplay display, EGLConfig config,
                              EGLint attribute, EGLint* value);
EGLBoolean eglGetConfigs(EGLDisplay display, EGLConfig* configs,
                         EGLint config_size, EGLint* num_config);
EGLContext eglCreateContext(EGLDisplay display, EGLConfig config,
                            EGLContext share_context,
                            const EGLint* attrib_list);
EGLBoolean eglDestroyContext(EGLDisplay display, EGLContext context);
EGLSurface eglCreateWindowSurface(EGLDisplay display, EGLConfig config,
                                  EGLNativeWindowType win,
                                  const EGLint* attrib_list);
EGLSurface eglCreatePbufferSurface(EGLDisplay display, EGLConfig config,
                                   const EGLint* attrib_list);
EGLBoolean eglDestroySurface(EGLDisplay display, EGLSurface surface);
EGLBoolean eglMakeCurrent(EGLDisplay display, EGLSurface draw,
                          EGLSurface read_surface, EGLContext context);
EGLBoolean eglSwapBuffers(EGLDisplay display, EGLSurface surface);
EGLBoolean eglSwapInterval(EGLDisplay display, EGLint interval);
EGLint eglGetError(void);
EGLBoolean eglQuerySurface(EGLDisplay display, EGLSurface surface,
                           EGLint attribute, EGLint* value);
const char* eglQueryString(EGLDisplay display, EGLint name);
EGLBoolean eglBindAPI(EGLenum api);
EGLenum eglQueryAPI(void);
EGLContext eglGetCurrentContext(void);
EGLDisplay eglGetCurrentDisplay(void);
EGLSurface eglGetCurrentSurface(EGLint readdraw);
void* eglGetProcAddress(const char* procname);
EGLBoolean eglReleaseThread(void);

}  // extern "C"

namespace {

struct ProcEntry {
    const char* name;
    void* address;
};

const ProcEntry kOurEglProcs[] = {
    {"eglGetDisplay", fn_to_void(&eglGetDisplay)},
    {"eglGetPlatformDisplay", fn_to_void(&eglGetPlatformDisplay)},
    {"eglGetPlatformDisplayEXT", fn_to_void(&eglGetPlatformDisplayEXT)},
    {"eglInitialize", fn_to_void(&eglInitialize)},
    {"eglTerminate", fn_to_void(&eglTerminate)},
    {"eglChooseConfig", fn_to_void(&eglChooseConfig)},
    {"eglGetConfigAttrib", fn_to_void(&eglGetConfigAttrib)},
    {"eglGetConfigs", fn_to_void(&eglGetConfigs)},
    {"eglCreateContext", fn_to_void(&eglCreateContext)},
    {"eglDestroyContext", fn_to_void(&eglDestroyContext)},
    {"eglCreateWindowSurface", fn_to_void(&eglCreateWindowSurface)},
    {"eglCreatePbufferSurface", fn_to_void(&eglCreatePbufferSurface)},
    {"eglDestroySurface", fn_to_void(&eglDestroySurface)},
    {"eglMakeCurrent", fn_to_void(&eglMakeCurrent)},
    {"eglSwapBuffers", fn_to_void(&eglSwapBuffers)},
    {"eglSwapInterval", fn_to_void(&eglSwapInterval)},
    {"eglGetError", fn_to_void(&eglGetError)},
    {"eglQuerySurface", fn_to_void(&eglQuerySurface)},
    {"eglQueryString", fn_to_void(&eglQueryString)},
    {"eglBindAPI", fn_to_void(&eglBindAPI)},
    {"eglQueryAPI", fn_to_void(&eglQueryAPI)},
    {"eglGetCurrentContext", fn_to_void(&eglGetCurrentContext)},
    {"eglGetCurrentDisplay", fn_to_void(&eglGetCurrentDisplay)},
    {"eglGetCurrentSurface", fn_to_void(&eglGetCurrentSurface)},
    {"eglGetProcAddress", fn_to_void(&eglGetProcAddress)},
    {"eglReleaseThread", fn_to_void(&eglReleaseThread)},
    {"glDrawArrays", fn_to_void(&glDrawArrays)},
    {"glDrawElements", fn_to_void(&glDrawElements)},
    {"glDrawArraysInstanced", fn_to_void(&glDrawArraysInstanced)},
    {"glDrawElementsInstanced", fn_to_void(&glDrawElementsInstanced)},
    {"glDrawRangeElements", fn_to_void(&glDrawRangeElements)},
    {"glViewport", fn_to_void(&glViewport)},
    {"glScissor", fn_to_void(&glScissor)},
};

}  // namespace

extern "C" {

EGLDisplay choose_host_display() {
    std::lock_guard<std::mutex> window_lock(g_window_mutex);
    int selected_backend = TONIC_WINDOW_BACKEND_NONE;
    uint32_t platform = kEglPlatformSurfacelessMesa;
    void* native_display = nullptr;
    if (g_windowed_allowed.load(std::memory_order_acquire)) {
        if (!g_host_window.display_connected()) {
            const OriginalEnvironment& env = original_environment();
            const char* wayland_name =
                env.have_wayland && !env.wayland.empty()
                    ? env.wayland.c_str()
                    : nullptr;
            const char* x11_name =
                env.have_display && !env.display.empty() ? env.display.c_str()
                                                         : nullptr;
            if (!g_host_window.connect_display(wayland_name, x11_name)) {
                std::fprintf(stderr,
                             "[graphics] cpu-render display unavailable (%s); "
                             "falling back to offscreen surfaceless rendering\n",
                             g_host_window.last_error());
            }
        }
        if (g_host_window.display_connected()) {
            selected_backend = g_host_window.backend();
            platform = g_host_window.egl_platform();
            native_display = g_host_window.egl_native_display();
            if (platform == 0) {
                selected_backend = TONIC_WINDOW_BACKEND_NONE;
            }
        }
    }
    if (selected_backend != TONIC_WINDOW_BACKEND_NONE) {
        EGLDisplay display =
            g_host.get_platform_display(platform, native_display, nullptr);
        if (display != nullptr) {
            g_selected_display_backend.store(selected_backend,
                                             std::memory_order_release);
            g_window_egl_display = display;
            std::printf(
                "[graphics] cpu-render display: %s%s\n",
                selected_backend == TONIC_WINDOW_BACKEND_WAYLAND ? "wayland"
                                                                 : "x11",
                g_host.create_platform_window_surface != nullptr
                    ? ""
                    : " (legacy window surface path)");
            std::fflush(stdout);
            return display;
        }
        std::fprintf(stderr,
                     "[graphics] cpu-render display setup failed; falling back "
                     "to offscreen surfaceless rendering\n");
        g_host_window.disconnect();
        g_window_egl_display = nullptr;
    }
    g_selected_display_backend.store(TONIC_WINDOW_BACKEND_NONE,
                                     std::memory_order_release);
    g_window_egl_display = nullptr;
    EGLDisplay display = g_host.get_platform_display(
        kEglPlatformSurfacelessMesa, nullptr, nullptr);
    if (display == nullptr) {
        set_error("eglGetPlatformDisplay(EGL_PLATFORM_SURFACELESS_MESA) returned null");
    }
    return display;
}

EGLDisplay eglGetDisplay(EGLNativeDisplayType display_id) {
    (void)display_id;
    if (!ensure_host()) {
        return nullptr;
    }
    return choose_host_display();
}

EGLDisplay eglGetPlatformDisplay(EGLenum platform, void* native_display,
                                 const void* attrib_list) {
    (void)platform;
    (void)native_display;
    (void)attrib_list;
    if (!ensure_host()) {
        return nullptr;
    }
    return choose_host_display();
}

EGLDisplay eglGetPlatformDisplayEXT(EGLenum platform, void* native_display,
                                    const void* attrib_list) {
    return eglGetPlatformDisplay(platform, native_display, attrib_list);
}

EGLBoolean eglInitialize(EGLDisplay display, EGLint* major, EGLint* minor) {
    if (!ensure_host()) {
        return kEglFalse;
    }
    return g_host.initialize(display, major, minor);
}

EGLBoolean eglTerminate(EGLDisplay display) {
    if (!ensure_host()) {
        return kEglFalse;
    }
    bool owns_window_display = false;
    {
        std::lock_guard<std::mutex> window_lock(g_window_mutex);
        owns_window_display =
            g_window_egl_display != nullptr && g_window_egl_display == display;
        if (owns_window_display) {
            g_window_egl_display = nullptr;
        }
    }
    EGLBoolean ok = g_host.terminate(display);
    if (owns_window_display) {
        std::lock_guard<std::mutex> window_lock(g_window_mutex);
        if (g_host_window.display_connected()) {
            g_host_window.disconnect();
        }
        g_selected_display_backend.store(TONIC_WINDOW_BACKEND_NONE,
                                         std::memory_order_release);
    }
    return ok;
}

EGLBoolean eglChooseConfig(EGLDisplay display, const EGLint* attrib_list,
                           EGLConfig* configs, EGLint config_size,
                           EGLint* num_config) {
    if (!ensure_host()) {
        return kEglFalse;
    }
    const bool windowed_display =
        g_selected_display_backend.load(std::memory_order_acquire) !=
        TONIC_WINDOW_BACKEND_NONE;
    std::vector<EGLint> rewritten;
    bool has_surface_type = false;
    if (attrib_list != nullptr) {
        for (const EGLint* p = attrib_list; p[0] != kEglNone; p += 2) {
            EGLint key = p[0];
            EGLint value = p[1];
            if (key == kEglSurfaceType) {
                has_surface_type = true;
                if (!windowed_display) {
                    // Surfaceless configs only advertise pbuffer surfaces.
                    // Guests ask for EGL_WINDOW_BIT because Android has
                    // windows; our offscreen eglCreateWindowSurface maps that
                    // to a pbuffer.
                    value = kEglPbufferBit;
                }
            }
            rewritten.push_back(key);
            rewritten.push_back(value);
        }
    }
    if (!has_surface_type) {
        rewritten.push_back(kEglSurfaceType);
        rewritten.push_back(windowed_display ? kEglWindowBit
                                             : kEglPbufferBit);
    }
    rewritten.push_back(kEglNone);
    return g_host.choose_config(display, rewritten.data(), configs, config_size,
                                num_config);
}

EGLBoolean eglGetConfigAttrib(EGLDisplay display, EGLConfig config,
                              EGLint attribute, EGLint* value) {
    if (!ensure_host()) {
        return kEglFalse;
    }
    EGLBoolean ok = g_host.get_config_attrib(display, config, attribute, value);
    if (ok && attribute == kEglSurfaceType && value != nullptr) {
        *value |= kEglWindowBit;
    }
    return ok;
}

EGLBoolean eglGetConfigs(EGLDisplay display, EGLConfig* configs,
                         EGLint config_size, EGLint* num_config) {
    if (!ensure_host() || g_host.get_configs == nullptr) {
        return kEglFalse;
    }
    return g_host.get_configs(display, configs, config_size, num_config);
}

EGLContext eglCreateContext(EGLDisplay display, EGLConfig config,
                            EGLContext share_context,
                            const EGLint* attrib_list) {
    if (!ensure_host()) {
        return nullptr;
    }
    return g_host.create_context(display, config, share_context, attrib_list);
}

EGLBoolean eglDestroyContext(EGLDisplay display, EGLContext context) {
    if (!ensure_host()) {
        return kEglFalse;
    }
    return g_host.destroy_context(display, context);
}

EGLSurface eglCreateWindowSurface(EGLDisplay display, EGLConfig config,
                                  EGLNativeWindowType win,
                                  const EGLint* attrib_list) {
    (void)attrib_list;
    if (!ensure_host()) {
        return nullptr;
    }
    int mode = TONIC_GRAPHICS_MODE_MINIMAL;
    int virtual_width = TONIC_HEADLESS_DEFAULT_WIDTH;
    int virtual_height = TONIC_HEADLESS_DEFAULT_HEIGHT;
    int target_width = TONIC_HEADLESS_MINIMAL_TARGET_SIZE;
    int target_height = TONIC_HEADLESS_MINIMAL_TARGET_SIZE;
    {
        std::lock_guard<std::mutex> lock(g_state_mutex);
        mode = g_mode;
        virtual_width = g_virtual_width;
        virtual_height = g_virtual_height;
        target_width = g_target_width;
        target_height = g_target_height;
    }

    EGLSurface host_surface = nullptr;
    bool have_window = false;
    bool os_window = false;
    int actual_width = target_width;
    int actual_height = target_height;

    if (win != nullptr && mode == TONIC_GRAPHICS_MODE_CPU_RENDER) {
        {
            std::lock_guard<std::mutex> window_lock(g_window_mutex);
            if (g_host_window.display_connected()) {
                if (!g_host_window.has_window() &&
                    !g_host_window.create_window(target_width, target_height,
                                                 "Tonic")) {
                    std::fprintf(stderr,
                                 "[graphics] cpu-render window creation failed "
                                 "(%s); using offscreen pbuffer\n",
                                 g_host_window.last_error());
                }
                if (g_host_window.has_window()) {
                    have_window = true;
                    os_window = true;
                    actual_width = g_host_window.width();
                    actual_height = g_host_window.height();
                    std::printf(
                        "[graphics] window: backend=%s size=%dx%d (%s surface)\n",
                        g_host_window.backend() == TONIC_WINDOW_BACKEND_WAYLAND
                            ? "wayland"
                            : "x11",
                        actual_width, actual_height,
                        g_host.create_platform_window_surface != nullptr
                            ? "platform"
                            : "legacy");
                    std::fflush(stdout);
                    if (g_host.create_platform_window_surface != nullptr) {
                        if (g_host_window.backend() ==
                            TONIC_WINDOW_BACKEND_X11) {
                            unsigned long xid =
                                g_host_window.x11_window_id();
                            host_surface =
                                g_host.create_platform_window_surface(
                                    display, config, &xid, nullptr);
                        } else {
                            host_surface =
                                g_host.create_platform_window_surface(
                                    display, config,
                                    g_host_window.egl_native_window(),
                                    nullptr);
                        }
                    }
                    if (host_surface == nullptr &&
                        g_host.create_window_surface != nullptr) {
                        host_surface = g_host.create_window_surface(
                            display, config,
                            static_cast<EGLNativeWindowType>(
                                g_host_window.egl_native_window()),
                            nullptr);
                    }
                    if (host_surface == nullptr) {
                        set_error(
                            "windowed eglCreateWindowSurface failed; check "
                            "the display/EGL platform setup");
                        g_host_window.destroy_window();
                        have_window = false;
                        os_window = false;
                    }
                }
            }
        }
    }

    if (host_surface == nullptr) {
        actual_width = target_width;
        actual_height = target_height;
        // A surface cannot grow later, and games rebuild theirs when they
        // rejoin. Leave room for cpu-render, or the switch stays at 64x64.
        // An explicit target size is kept as requested.
        if (mode == TONIC_GRAPHICS_MODE_MINIMAL &&
            target_width == TONIC_HEADLESS_MINIMAL_TARGET_SIZE &&
            target_height == TONIC_HEADLESS_MINIMAL_TARGET_SIZE) {
            actual_width = std::max(target_width, virtual_width);
            actual_height = std::max(target_height, virtual_height);
        }
        EGLint pbuffer_attribs[] = {
            kEglWidth, actual_width,
            kEglHeight, actual_height,
            kEglNone,
        };
        host_surface =
            g_host.create_pbuffer_surface(display, config, pbuffer_attribs);
        if (host_surface == nullptr) {
            return nullptr;
        }
        if (mode == TONIC_GRAPHICS_MODE_CPU_RENDER && !have_window) {
            std::printf(
                "[graphics] offscreen cpu-render pbuffer %dx%d\n",
                target_width, target_height);
            std::fflush(stdout);
        }
        os_window = false;
    }

    if (os_window) {
        std::lock_guard<std::mutex> lock(g_state_mutex);
        g_host_window_width = actual_width;
        g_host_window_height = actual_height;
        g_target_width = actual_width;
        g_target_height = actual_height;
        target_width = actual_width;
        target_height = actual_height;
    }

    EGLSurface handle = register_surface(
        host_surface, mode, target_width, target_height, actual_width,
        actual_height, virtual_width, virtual_height, true, os_window);
    if (handle == nullptr) {
        g_host.destroy_surface(display, host_surface);
    }
    return handle;
}

EGLSurface eglCreatePbufferSurface(EGLDisplay display, EGLConfig config,
                                   const EGLint* attrib_list) {
    if (!ensure_host()) {
        return nullptr;
    }
    int mode = TONIC_GRAPHICS_MODE_MINIMAL;
    int default_width = 0;
    int default_height = 0;
    {
        std::lock_guard<std::mutex> lock(g_state_mutex);
        mode = g_mode;
        default_width = g_target_width;
        default_height = g_target_height;
    }
    int requested_width = 0;
    int requested_height = 0;
    bool has_width = false;
    bool has_height = false;
    std::vector<EGLint> rewritten;
    if (attrib_list != nullptr) {
        for (const EGLint* p = attrib_list; p[0] != kEglNone; p += 2) {
            if (p[0] == kEglWidth) {
                requested_width = p[1];
                has_width = true;
            } else if (p[0] == kEglHeight) {
                requested_height = p[1];
                has_height = true;
            }
            rewritten.push_back(p[0]);
            rewritten.push_back(p[1]);
        }
    }
    if (requested_width <= 0) {
        requested_width = default_width;
    }
    if (requested_height <= 0) {
        requested_height = default_height;
    }
    if (!has_width) {
        rewritten.push_back(kEglWidth);
        rewritten.push_back(requested_width);
    }
    if (!has_height) {
        rewritten.push_back(kEglHeight);
        rewritten.push_back(requested_height);
    }
    rewritten.push_back(kEglNone);
    EGLSurface host_surface = g_host.create_pbuffer_surface(
        display, config, rewritten.data());
    if (host_surface == nullptr) {
        return nullptr;
    }
    EGLSurface handle = register_surface(
        host_surface, mode, requested_width, requested_height, requested_width,
        requested_height, requested_width, requested_height, false, false);
    if (handle == nullptr) {
        g_host.destroy_surface(display, host_surface);
    }
    return handle;
}

EGLBoolean eglDestroySurface(EGLDisplay display, EGLSurface surface) {
    if (!ensure_host()) {
        return kEglFalse;
    }
    SurfaceRecord* rec = nullptr;
    {
        std::lock_guard<std::mutex> lock(g_state_mutex);
        auto it = g_surfaces.find(surface);
        if (it != g_surfaces.end()) {
            rec = it->second;
            g_surfaces.erase(it);
            g_host_surfaces.erase(rec->host_surface);
        }
    }
    if (rec == nullptr) {
        return g_host.destroy_surface(display, surface);
    }
    if (t_current_draw == surface) {
        t_current_draw = nullptr;
    }
    EGLBoolean ok = g_host.destroy_surface(display, rec->host_surface);
    if (!ok) {
        std::lock_guard<std::mutex> lock(g_state_mutex);
        g_surfaces[surface] = rec;
        g_host_surfaces[rec->host_surface] = rec;
        return kEglFalse;
    }
    delete rec;
    return kEglTrue;
}

EGLBoolean eglMakeCurrent(EGLDisplay display, EGLSurface draw,
                          EGLSurface read_surface, EGLContext context) {
    if (!ensure_host()) {
        return kEglFalse;
    }
    EGLSurface host_draw = draw;
    EGLSurface host_read = read_surface;
    {
        std::lock_guard<std::mutex> lock(g_state_mutex);
        auto draw_it = g_surfaces.find(draw);
        if (draw_it != g_surfaces.end()) {
            host_draw = draw_it->second->host_surface;
        }
        auto read_it = g_surfaces.find(read_surface);
        if (read_it != g_surfaces.end()) {
            host_read = read_it->second->host_surface;
        }
    }
    EGLBoolean ok =
        g_host.make_current(display, host_draw, host_read, context);
    if (ok) {
        t_current_draw = (draw == nullptr || context == nullptr) ? nullptr : draw;
    }
    return ok;
}

EGLBoolean eglSwapBuffers(EGLDisplay display, EGLSurface surface) {
    if (!ensure_host()) {
        return kEglFalse;
    }

    int window_width = 0;
    int window_height = 0;
    {
        std::lock_guard<std::mutex> window_lock(g_window_mutex);
        if (g_host_window.display_connected() && g_host_window.has_window()) {
            g_host_window.pump_events();
            window_width = g_host_window.width();
            window_height = g_host_window.height();
        }
    }
    if (window_width > 0 && window_height > 0) {
        std::lock_guard<std::mutex> lock(g_state_mutex);
        if (window_width != g_host_window_width ||
            window_height != g_host_window_height) {
            g_host_window_width = window_width;
            g_host_window_height = window_height;
            g_target_width = window_width;
            g_target_height = window_height;
            g_virtual_width = window_width;
            g_virtual_height = window_height;
            for (auto& entry : g_surfaces) {
                SurfaceRecord* rec = entry.second;
                if (rec != nullptr && rec->os_window) {
                    rec->target_width = window_width;
                    rec->target_height = window_height;
                    rec->actual_width = window_width;
                    rec->actual_height = window_height;
                    rec->virtual_width = window_width;
                    rec->virtual_height = window_height;
                }
            }
        }
    }

    // Pump host window events and apply any resize before servicing the
    // frame callback so screenshots observe the latest window geometry.
    invoke_frame_callback();
    pace_frame();

    EGLSurface host_surface = surface;
    bool skip = false;
    {
        std::lock_guard<std::mutex> lock(g_state_mutex);
        auto it = g_surfaces.find(surface);
        if (it != g_surfaces.end()) {
            host_surface = it->second->host_surface;
        }
        skip = g_skip_swaps;
        ++g_swap_requests;
        if (skip) {
            ++g_swaps_skipped;
        }
    }
    if (skip) {
        return kEglTrue;
    }
    EGLBoolean ok = g_host.swap_buffers(display, host_surface);
    if (ok) {
        std::lock_guard<std::mutex> lock(g_state_mutex);
        ++g_swaps_performed;
    }
    return ok;
}

EGLBoolean eglSwapInterval(EGLDisplay display, EGLint interval) {
    (void)interval;
    if (!ensure_host()) {
        return kEglFalse;
    }
    if (g_host.swap_interval == nullptr) {
        return kEglTrue;
    }
    return g_host.swap_interval(display, 0);
}

EGLint eglGetError(void) {
    if (!ensure_host()) {
        return kEglNotInitialized;
    }
    return g_host.get_error();
}

EGLBoolean eglQuerySurface(EGLDisplay display, EGLSurface surface,
                           EGLint attribute, EGLint* value) {
    if (!ensure_host()) {
        return kEglFalse;
    }
    bool window_mapped = false;
    int virtual_width = 0;
    int virtual_height = 0;
    EGLSurface host_surface = surface;
    {
        std::lock_guard<std::mutex> lock(g_state_mutex);
        auto it = g_surfaces.find(surface);
        if (it != g_surfaces.end()) {
            window_mapped = it->second->window_mapped;
            virtual_width = it->second->virtual_width;
            virtual_height = it->second->virtual_height;
            host_surface = it->second->host_surface;
        }
    }
    if (window_mapped && attribute == kEglWidth) {
        if (value == nullptr) {
            return kEglFalse;
        }
        *value = virtual_width;
        return kEglTrue;
    }
    if (window_mapped && attribute == kEglHeight) {
        if (value == nullptr) {
            return kEglFalse;
        }
        *value = virtual_height;
        return kEglTrue;
    }
    return g_host.query_surface(display, host_surface, attribute, value);
}

const char* eglQueryString(EGLDisplay display, EGLint name) {
    if (!ensure_host() || g_host.query_string == nullptr) {
        return nullptr;
    }
    return g_host.query_string(display, name);
}

EGLBoolean eglBindAPI(EGLenum api) {
    if (!ensure_host()) {
        return kEglFalse;
    }
    return g_host.bind_api(api);
}

EGLenum eglQueryAPI(void) {
    if (!ensure_host() || g_host.query_api == nullptr) {
        return 0x30A0;  // EGL_OPENGL_ES_API
    }
    return g_host.query_api();
}

EGLContext eglGetCurrentContext(void) {
    if (!ensure_host() || g_host.get_current_context == nullptr) {
        return nullptr;
    }
    return g_host.get_current_context();
}

EGLDisplay eglGetCurrentDisplay(void) {
    if (!ensure_host() || g_host.get_current_display == nullptr) {
        return nullptr;
    }
    return g_host.get_current_display();
}

EGLSurface eglGetCurrentSurface(EGLint readdraw) {
    if (!ensure_host() || g_host.get_current_surface == nullptr) {
        return nullptr;
    }
    EGLSurface host_surface = g_host.get_current_surface(readdraw);
    if (host_surface == nullptr) {
        return nullptr;
    }
    std::lock_guard<std::mutex> lock(g_state_mutex);
    auto it = g_host_surfaces.find(host_surface);
    if (it == g_host_surfaces.end()) {
        return host_surface;
    }
    return static_cast<void*>(it->second);
}

void* eglGetProcAddress(const char* procname) {
    if (procname == nullptr) {
        return nullptr;
    }
    for (const ProcEntry& entry : kOurEglProcs) {
        if (std::strcmp(entry.name, procname) == 0) {
            return entry.address;
        }
    }
    if (!ensure_host()) {
        return nullptr;
    }
    if (g_host.get_proc_address != nullptr) {
        void* addr = g_host.get_proc_address(procname);
        if (addr != nullptr) {
            return addr;
        }
    }
    if (g_host.gles_handle != nullptr) {
        ::dlerror();
        void* addr = ::dlsym(g_host.gles_handle, procname);
        if (addr != nullptr) {
            return addr;
        }
    }
    if (g_host.egl_handle != nullptr) {
        ::dlerror();
        return ::dlsym(g_host.egl_handle, procname);
    }
    return nullptr;
}

EGLBoolean eglReleaseThread(void) {
    if (!ensure_host() || g_host.release_thread == nullptr) {
        return kEglTrue;
    }
    return g_host.release_thread();
}

void glDrawArrays(uint32_t mode, int32_t first, int32_t count) {
    if (!ensure_host() || g_host.gl_draw_arrays == nullptr) {
        return;
    }
    if (should_skip_draw()) {
        return;
    }
    g_host.gl_draw_arrays(mode, first, count);
}

void glDrawElements(uint32_t mode, int32_t count, uint32_t type,
                    const void* indices) {
    if (!ensure_host() || g_host.gl_draw_elements == nullptr) {
        return;
    }
    if (should_skip_draw()) {
        return;
    }
    g_host.gl_draw_elements(mode, count, type, indices);
}

void glDrawArraysInstanced(uint32_t mode, int32_t first, int32_t count,
                           int32_t instancecount) {
    if (!ensure_host() || g_host.gl_draw_arrays_instanced == nullptr) {
        return;
    }
    if (should_skip_draw()) {
        return;
    }
    g_host.gl_draw_arrays_instanced(mode, first, count, instancecount);
}

void glDrawElementsInstanced(uint32_t mode, int32_t count, uint32_t type,
                             const void* indices, int32_t instancecount) {
    if (!ensure_host() || g_host.gl_draw_elements_instanced == nullptr) {
        return;
    }
    if (should_skip_draw()) {
        return;
    }
    g_host.gl_draw_elements_instanced(mode, count, type, indices, instancecount);
}

void glDrawRangeElements(uint32_t mode, uint32_t start, uint32_t end,
                         int32_t count, uint32_t type, const void* indices) {
    if (!ensure_host() || g_host.gl_draw_range_elements == nullptr) {
        return;
    }
    if (should_skip_draw()) {
        return;
    }
    g_host.gl_draw_range_elements(mode, start, end, count, type, indices);
}

void glViewport(int32_t x, int32_t y, int32_t width, int32_t height) {
    if (!ensure_host() || g_host.gl_viewport == nullptr) {
        return;
    }
    scale_default_framebuffer_rect(x, y, width, height);
    g_host.gl_viewport(x, y, width, height);
}

void glScissor(int32_t x, int32_t y, int32_t width, int32_t height) {
    if (!ensure_host() || g_host.gl_scissor == nullptr) {
        return;
    }
    scale_default_framebuffer_rect(x, y, width, height);
    g_host.gl_scissor(x, y, width, height);
}

int validate_tuning(int mode, int virtual_width, int virtual_height,
                    int target_width, int target_height, int skip_swaps,
                    int draw_skip_mode, int draw_skip_n, int target_fps) {
    if (mode != TONIC_GRAPHICS_MODE_MINIMAL &&
        mode != TONIC_GRAPHICS_MODE_CPU_RENDER) {
        set_error("invalid Tonic graphics mode");
        return -1;
    }
    if (virtual_width <= 0 || virtual_height <= 0 ||
        virtual_width > TONIC_HEADLESS_MAX_DIMENSION ||
        virtual_height > TONIC_HEADLESS_MAX_DIMENSION) {
        set_error("virtual viewport dimensions must be between 1 and 16384");
        return -2;
    }
    if (target_width <= 0 || target_height <= 0 ||
        target_width > TONIC_HEADLESS_MAX_DIMENSION ||
        target_height > TONIC_HEADLESS_MAX_DIMENSION) {
        set_error("render target dimensions must be between 1 and 16384");
        return -3;
    }
    if (skip_swaps != 0 && skip_swaps != 1) {
        set_error("skip_swaps must be 0 or 1");
        return -4;
    }
    if (draw_skip_mode != TONIC_DRAW_SKIP_OFF &&
        draw_skip_mode != TONIC_DRAW_SKIP_ALL &&
        draw_skip_mode != TONIC_DRAW_SKIP_EVERY_N) {
        set_error("invalid draw-skip mode");
        return -5;
    }
    if (draw_skip_mode == TONIC_DRAW_SKIP_EVERY_N && draw_skip_n < 2) {
        set_error("every-n draw skipping requires n >= 2");
        return -6;
    }
    if (target_fps < 1 || target_fps > 240) {
        set_error("target_fps must be between 1 and 240");
        return -7;
    }
    return 0;
}

void apply_policy_counters(int skip_swaps, int draw_skip_mode, int draw_skip_n,
                           int target_fps) {
    g_draw_skip_mode.store(draw_skip_mode, std::memory_order_relaxed);
    g_draw_skip_n.store(draw_skip_mode == TONIC_DRAW_SKIP_EVERY_N ? draw_skip_n : 1,
                        std::memory_order_relaxed);
    g_draw_calls.store(0, std::memory_order_relaxed);
    g_draws_performed.store(0, std::memory_order_relaxed);
    g_draws_skipped.store(0, std::memory_order_relaxed);
    g_target_fps.store(target_fps, std::memory_order_relaxed);
    {
        std::lock_guard<std::mutex> lock(g_pace_mutex);
        g_pace_active = false;
        g_pace_next = std::chrono::steady_clock::time_point{};
    }
    (void)skip_swaps;
}

int tonic_headless_egl_configure(int mode, int virtual_width, int virtual_height,
                                 int target_width, int target_height,
                                 int skip_swaps, int draw_skip_mode,
                                 int draw_skip_n, int target_fps) {
    int rc = validate_tuning(mode, virtual_width, virtual_height, target_width,
                             target_height, skip_swaps, draw_skip_mode,
                             draw_skip_n, target_fps);
    if (rc != 0) {
        return rc;
    }
    g_env_mode.store(mode, std::memory_order_release);
    set_mode_environment(mode);
    {
        std::lock_guard<std::mutex> lock(g_state_mutex);
        g_mode = mode;
        g_virtual_width = virtual_width;
        g_virtual_height = virtual_height;
        g_target_width = target_width;
        g_target_height = target_height;
        g_skip_swaps = skip_swaps != 0;
        g_swap_requests = 0;
        g_swaps_performed = 0;
        g_swaps_skipped = 0;
    }
    apply_policy_counters(skip_swaps, draw_skip_mode, draw_skip_n, target_fps);
    g_last_error[0] = '\0';
    return 0;
}

int tonic_headless_egl_apply_runtime_config(int mode, int virtual_width,
                                            int virtual_height, int target_width,
                                            int target_height, int skip_swaps,
                                            int draw_skip_mode, int draw_skip_n,
                                            int target_fps) {
    int rc = validate_tuning(mode, virtual_width, virtual_height, target_width,
                             target_height, skip_swaps, draw_skip_mode,
                             draw_skip_n, target_fps);
    if (rc != 0) {
        return rc;
    }
    if (!ensure_host()) {
        return -10;
    }
    const int active_backend =
        g_selected_display_backend.load(std::memory_order_acquire);
    if (active_backend != TONIC_WINDOW_BACKEND_NONE) {
        if (mode != TONIC_GRAPHICS_MODE_CPU_RENDER) {
            set_error(
                "SetMode minimal is unsupported while an OS-window EGL "
                "display is active; recreate the display by restarting with "
                "--graphics-mode minimal");
            return -20;
        }
        std::lock_guard<std::mutex> lock(g_state_mutex);
        if (target_width != g_target_width ||
            target_height != g_target_height ||
            virtual_width != g_virtual_width ||
            virtual_height != g_virtual_height) {
            set_error(
                "changing render target or viewport dimensions with an "
                "OS-window EGL display requires recreating the display; "
                "restart with the new --render-size/--viewport");
            return -21;
        }
        g_skip_swaps = skip_swaps != 0;
        g_swap_requests = 0;
        g_swaps_performed = 0;
        g_swaps_skipped = 0;
        apply_policy_counters(skip_swaps, draw_skip_mode, draw_skip_n,
                              target_fps);
        g_last_error[0] = '\0';
        return 0;
    }
    {
        std::lock_guard<std::mutex> lock(g_state_mutex);
        int effective_width = target_width;
        int effective_height = target_height;
        bool have_offscreen = false;
        for (auto& entry : g_surfaces) {
            SurfaceRecord* rec = entry.second;
            if (rec == nullptr || rec->os_window) {
                continue;
            }
            have_offscreen = true;
            if (rec->actual_width > 0) {
                effective_width = std::min(effective_width, rec->actual_width);
            }
            if (rec->actual_height > 0) {
                effective_height = std::min(effective_height, rec->actual_height);
            }
        }
        g_mode = mode;
        g_virtual_width = virtual_width;
        g_virtual_height = virtual_height;
        g_target_width = have_offscreen ? effective_width : target_width;
        g_target_height = have_offscreen ? effective_height : target_height;
        g_skip_swaps = skip_swaps != 0;
        g_swap_requests = 0;
        g_swaps_performed = 0;
        g_swaps_skipped = 0;
        for (auto& entry : g_surfaces) {
            SurfaceRecord* rec = entry.second;
            if (rec == nullptr) {
                continue;
            }
            rec->mode = mode;
            if (!rec->os_window) {
                rec->virtual_width = virtual_width;
                rec->virtual_height = virtual_height;
                const int actual_w =
                    rec->actual_width > 0 ? rec->actual_width : target_width;
                const int actual_h =
                    rec->actual_height > 0 ? rec->actual_height : target_height;
                rec->target_width = std::min(target_width, actual_w);
                rec->target_height = std::min(target_height, actual_h);
            }
        }
    }
    apply_policy_counters(skip_swaps, draw_skip_mode, draw_skip_n, target_fps);
    g_last_error[0] = '\0';
    return 0;
}

int tonic_headless_egl_mode(void) {
    std::lock_guard<std::mutex> lock(g_state_mutex);
    return g_mode;
}

int tonic_headless_egl_virtual_width(void) {
    std::lock_guard<std::mutex> lock(g_state_mutex);
    return g_virtual_width;
}

int tonic_headless_egl_virtual_height(void) {
    std::lock_guard<std::mutex> lock(g_state_mutex);
    return g_virtual_height;
}

int tonic_headless_egl_target_width(void) {
    std::lock_guard<std::mutex> lock(g_state_mutex);
    return g_target_width;
}

int tonic_headless_egl_target_height(void) {
    std::lock_guard<std::mutex> lock(g_state_mutex);
    return g_target_height;
}

uint64_t tonic_headless_egl_swap_requests(void) {
    std::lock_guard<std::mutex> lock(g_state_mutex);
    return g_swap_requests;
}

uint64_t tonic_headless_egl_swaps_performed(void) {
    std::lock_guard<std::mutex> lock(g_state_mutex);
    return g_swaps_performed;
}

uint64_t tonic_headless_egl_swaps_skipped(void) {
    std::lock_guard<std::mutex> lock(g_state_mutex);
    return g_swaps_skipped;
}

uint64_t tonic_headless_egl_draw_calls(void) {
    return g_draw_calls.load(std::memory_order_relaxed);
}

uint64_t tonic_headless_egl_draws_performed(void) {
    return g_draws_performed.load(std::memory_order_relaxed);
}

uint64_t tonic_headless_egl_draws_skipped(void) {
    return g_draws_skipped.load(std::memory_order_relaxed);
}

int tonic_headless_egl_software_env_forced(void) {
    const char* value = ::getenv("LIBGL_ALWAYS_SOFTWARE");
    return value != nullptr && std::strcmp(value, "1") == 0 ? 1 : 0;
}

int tonic_headless_egl_read_frame_rgba(uint8_t* out, size_t out_len,
                                       int* out_width, int* out_height) {
    if (!ensure_host()) {
        return -10;
    }
    SurfaceRecord rec_copy;
    bool found = false;
    {
        std::lock_guard<std::mutex> lock(g_state_mutex);
        auto it = g_surfaces.find(t_current_draw);
        if (it != g_surfaces.end() && it->second != nullptr) {
            rec_copy = *it->second;
            found = true;
        }
    }
    if (!found || !rec_copy.window_mapped) {
        set_error("no current headless window surface");
        return -11;
    }
    if (rec_copy.mode != TONIC_GRAPHICS_MODE_CPU_RENDER) {
        set_error("read_frame_rgba requires cpu-render mode");
        return -12;
    }
    const int width = rec_copy.target_width;
    const int height = rec_copy.target_height;
    if (width <= 0 || height <= 0) {
        set_error("invalid offscreen target dimensions");
        return -13;
    }
    if (out == nullptr) {
        set_error("null RGBA output buffer");
        return -14;
    }
    const size_t expected =
        static_cast<size_t>(width) * static_cast<size_t>(height) * 4u;
    if (out_len < expected) {
        set_error("RGBA output buffer is too small");
        return -15;
    }

    // Read the default framebuffer, restoring whatever framebuffer and
    // GL_PACK_ALIGNMENT the guest had bound before returning.
    int32_t previous_framebuffer = 0;
    int32_t previous_pack_alignment = 4;
    g_host.gl_get_integer_v(kGlFramebufferBinding, &previous_framebuffer);
    g_host.gl_get_integer_v(kGlPackAlignment, &previous_pack_alignment);
    if (previous_pack_alignment <= 0) {
        previous_pack_alignment = 4;
    }
    g_host.gl_bind_framebuffer(kGlFramebuffer, 0);
    g_host.gl_pixel_store_i(kGlPackAlignment, 1);
    g_host.gl_finish();
    while (g_host.gl_get_error() != 0) {
    }
    g_host.gl_read_pixels(0, 0, width, height, kGlRgba, kGlUnsignedByte, out);
    g_host.gl_pixel_store_i(kGlPackAlignment, previous_pack_alignment);
    g_host.gl_finish();
    const uint32_t gl_error = g_host.gl_get_error();
    g_host.gl_bind_framebuffer(
        kGlFramebuffer,
        previous_framebuffer > 0 ? static_cast<uint32_t>(previous_framebuffer)
                                 : 0u);
    if (gl_error != 0) {
        set_error_code("glReadPixels failed", static_cast<int>(gl_error));
        return -16;
    }
    if (out_width != nullptr) {
        *out_width = width;
    }
    if (out_height != nullptr) {
        *out_height = height;
    }
    return 0;
}

int tonic_headless_egl_frame_dimensions(int* out_width, int* out_height) {
    if (!ensure_host()) {
        return -10;
    }
    SurfaceRecord rec_copy;
    bool found = false;
    {
        std::lock_guard<std::mutex> lock(g_state_mutex);
        auto it = g_surfaces.find(t_current_draw);
        if (it != g_surfaces.end() && it->second != nullptr) {
            rec_copy = *it->second;
            found = true;
        }
    }
    if (!found || !rec_copy.window_mapped) {
        set_error("no current headless window surface");
        return -11;
    }
    if (rec_copy.mode != TONIC_GRAPHICS_MODE_CPU_RENDER) {
        set_error("screenshots require cpu-render mode with a bound CPU frame");
        return -12;
    }
    if (rec_copy.target_width <= 0 || rec_copy.target_height <= 0) {
        set_error("invalid CPU render target dimensions");
        return -13;
    }
    if (out_width != nullptr) {
        *out_width = rec_copy.target_width;
    }
    if (out_height != nullptr) {
        *out_height = rec_copy.target_height;
    }
    return 0;
}

void tonic_headless_egl_set_frame_callback(TonicFrameCallback callback,
                                           void* user) {
    std::lock_guard<std::mutex> lock(g_callback_mutex);
    g_frame_callback = callback;
    g_frame_callback_user = user;
}

int tonic_headless_egl_window_backend(void) {
    std::lock_guard<std::mutex> lock(g_window_mutex);
    if (!g_host_window.has_window()) {
        return TONIC_WINDOW_BACKEND_NONE;
    }
    return g_host_window.backend();
}

int tonic_headless_egl_window_width(void) {
    std::lock_guard<std::mutex> lock(g_window_mutex);
    return g_host_window.has_window() ? g_host_window.width() : 0;
}

int tonic_headless_egl_window_height(void) {
    std::lock_guard<std::mutex> lock(g_window_mutex);
    return g_host_window.has_window() ? g_host_window.height() : 0;
}

unsigned long tonic_headless_egl_window_x11_id(void) {
    std::lock_guard<std::mutex> lock(g_window_mutex);
    return g_host_window.has_window() ? g_host_window.x11_window_id() : 0;
}

int tonic_headless_egl_poll_window_event(TonicWindowEvent* out) {
    if (out == nullptr) {
        return 0;
    }
    std::lock_guard<std::mutex> lock(g_window_mutex);
    return g_host_window.poll_event(out);
}

const char* tonic_headless_egl_last_error(void) {
    return g_last_error;
}

const void* tonic_egl_headless_symbols(size_t* count) {
    if (count != nullptr) {
        *count = sizeof(kOurEglProcs) / sizeof(kOurEglProcs[0]);
    }
    return kOurEglProcs;
}

}  // extern "C"
