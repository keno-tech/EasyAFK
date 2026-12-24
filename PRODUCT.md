# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

Each person runs EasyAFK locally on their own computer. Frequent users may keep around 50 saved profiles and need to distinguish them from clients currently connected.

## Product purpose

Help users pick a Roblox starting place, organize local account shortcuts, open individual sessions, check connection and resource usage, and stop or control the right client. A saved label identifies a shortcut. On macOS the app links it to a Roblox account that Roblox confirmed at sign-in.

## Operating constraints

The local Python server serves HTML, CSS and JavaScript on loopback. The browser keeps labels and Place IDs for that origin. The game catalog is an offline snapshot with embedded artwork. On macOS, the app opens Roblox's sign-in page once per account, keeps the session encrypted, and runs the client in the background. Without the app, a private system dialog asks for each launch. Credentials stay out of the dashboard. Docker capacity and join checks limit concurrent play independently of roster size.

## Interaction

Let one person steer every running client at once, always showing which ones are following. Let them also keep a few clients side by side and steer each one separately, always showing which one has the mouse and keyboard. Support keyboard game selection, long account lists, narrow windows, and reduced motion. Keep manual launch instructions accessible for users without the macOS integration. Preserve the Windows launcher's dashboard title check.
