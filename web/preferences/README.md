# Manual dashboard backup

Open **Pro → Cloud backup** on a linked computer with an active subscription or
trial. All three actions require confirmation. Opening the dialog, changing a
setting, starting EasyAFK and checking the subscription never trigger a backup.

- **Save** replaces the single backup shared by computers on this license.
- **Restore** applies the backup here. Sort and filter last for the current
  dashboard session. Language and the Side by side defaults use the dashboard's
  existing local storage. Individual screen widths still override the default.
- **Delete** removes the shared backup and leaves local settings intact.

ในเมนู **Pro → สำรองข้อมูลบนคลาวด์** เลือก **บันทึก** เพื่อแทนที่ข้อมูลสำรองที่ใช้ร่วมกัน
เลือก **กู้คืน** เพื่อใช้การตั้งค่าบนเครื่องนี้ หรือเลือก **ลบ** เพื่อลบข้อมูลสำรองบนคลาวด์
โดยไม่เปลี่ยนการตั้งค่าในเครื่อง ทุกครั้งต้องยืนยันก่อน ไม่มีการซิงค์อัตโนมัติ

## Data and access

The complete list of accepted settings is fixed.

| Field | Allowed values | Dashboard control |
| --- | --- | --- |
| `language` | `en`, `th` | Language |
| `sort` | `name`, `game`, `recent` | Saved accounts sort order |
| `filter` | `all`, `running`, `stopped` | List filter |
| `width` | Integer 4 through 24, or `null` for automatic fit | Side by side default size |
| `hide_list` | Boolean | Side by side list visibility |

Only the selected options travel. For example, sorting by game sends the
literal option `game`. Search text, profiles, names, IDs, individual screens,
game data, automation settings, credentials and cookies stay out of the backup.

The dashboard posts a local `preferences` operation. Python validates the
settings and calls `POST /api/v1/preferences/` using the existing subscription
transport and device bearer. JavaScript never receives the bearer. The service
checks the device, active user and current entitlement for every operation.
It derives ownership from the device's license. Browser sessions cannot grant
access or choose a different license.

The JSON request must fit in 512 bytes. A save includes the five settings.

```json
{"action":"save","preferences":{"language":"en","sort":"name","filter":"all","width":null,"hide_list":false}}
```

Restore and delete accept only `{"action":"restore"}` and `{"action":"delete"}`.
Restore returns `{"preferences":null}` if there is no backup, otherwise the
five settings under `preferences`. Save and delete return `{"ok":true}`.
The service keeps one database row per license. Unlinking a device or rotating
a key preserves that row. Deleting the license or its owner removes the row.
An expired entitlement blocks access even if the license still exists.

## Setup and verification

Run `python manage.py migrate` during deployment. From the web directory with
the existing project environment, run the offline tests using the following commands.

```sh
python manage.py test preferences
python manage.py makemigrations preferences --check --dry-run
```

The tests use a test database and replace the desktop transport with an in-process
test client. For the optional English and Thai UI check, run
`python preferences/browser_smoke.py` in the project's browser test environment
with Playwright and Chrome already installed. The test intercepts every page
request and uses synthetic dashboard data.
