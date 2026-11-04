# TSVAccess deployment

Ships the RFID daemon to the door terminals. Replaces the old routine of
logging into each Pi, `git pull`, `installAccess.sh`, restart by hand.

What one run does per device:

1. byte-compiles the four modules **on this machine** first, so a syntax error
   never reaches seven doors
2. copies the device's current `/opt/TSVAccess/*.py` to
   `/opt/TSVAccess/backup/<YYYYmmdd-HHMMSS>/` (newest 5 kept)
3. installs the modules from your working copy in `../../src`
4. installs dependencies **only if you ask** (`-e tsv_install_deps=true`)
5. renders `tsvaccess.service` from that device's hardware definition
6. `daemon-reload` + restart, but only when something actually changed

Devices that are off or out of the VPN are skipped, not fatal. The last task
prints which hosts were deployed and which were skipped.

Sources come from your working copy, not from `git pull` on the device, so
what you tested is exactly what ships.

## Layout

```
ansible.cfg                      connection + sudo defaults
deploy.yml                       the playbook
inventory/hosts.yml              the 7 terminals and what each one is
inventory/group_vars/all.yml     paths, file list, switches
inventory/group_vars/relais.yml  tsv_invert: false
inventory/group_vars/leds.yml    tsv_invert: true    -> -i
inventory/group_vars/extbuzzer.yml  tsv_buzzer: true -> -b
inventory/group_vars/display.yml    tsv_display: true   (TM1637)
templates/tsvaccess.service.j2   unit built from those flags
```

Hardware lives in **group membership** in `hosts.yml`, not in seven
near-identical host files. `host_vars/` is only for per-device exceptions.

## The fleet

| host | room | panel | buzzer | TM1637 | flags |
|------|------|-------|--------|--------|-------|
| tsvaccess1 | KR | Ampel / relais | self-pulsing | – | `-t 180` |
| tsvaccess2 | Sauna | 3 LEDs | extra, toggled | – | `-i -b -t 180` |
| tsvaccess3 | Nord | 3 LEDs | extra, toggled | – | `-i -b -t 180` |
| tsvaccess4 | Sauna | 3 LEDs | extra, toggled | yes | `-i -b -t 180` |
| tsvaccess5 | Dojo | Ampel / relais | self-pulsing | – | `-t 180` |
| tsvaccess6 | Saal | Ampel / relais | self-pulsing | – | `-t 180` |
| tsvaccess7 | KRMOS | 3 LEDs | extra, toggled | – | `-i -b -t 180` |

`-i` inverts the GPIOs for the small LED panels; the relais boards drive the
lamps directly and must not get it.

`-b` does **not** mean "has a buzzer". It means the buzzer cannot pulse by
itself and the app has to switch it on and off
(`RaspberryGPIO.alternateSignal`). The Ampel units have a buzzer that pulses
on its own, so they must stay without the flag — with it they would be far
too quiet, without it the extra buzzers on the LED units would drone steadily
for 5 s.

Note: tsvaccess3 is flagged `-b` but the physical buzzer is not fitted yet.

## Prerequisites

* `ansible-core` and the `community.general` collection (for `pacman`)
* your SSH key on each device — Ansible cannot use a password here, there is
  no `sshpass` installed:

  ```
  ssh-copy-id -i ~/.ssh/ed25519.pub alarm@tsvaccess1
  ```

* the `alarm` user needs sudo; it asks for the password, hence `-K` on every
  run (`become_ask_pass` is set in `ansible.cfg`, so even ad-hoc `ansible`
  commands will prompt)

## Usage

```bash
cd build/ansible

ansible-playbook deploy.yml -K                        # normal update
ansible-playbook deploy.yml -K -l tsvaccess3          # one device
ansible-playbook deploy.yml -K --check --diff         # dry run, changes nothing
ansible-playbook deploy.yml -K -e tsv_install_deps=true
ansible-playbook deploy.yml -K -e tsv_force_restart=true

# dependencies only - needs BOTH the tag and the switch
ansible-playbook deploy.yml -K --tags deps -e tsv_install_deps=true
```

Always worth doing before a fleet-wide change:

```bash
ansible-playbook deploy.yml -K -l tsvaccess3 --check --diff
```

## Variables

Set in `inventory/group_vars/all.yml`, override with `-e` or in `host_vars/`.

| variable | default | meaning |
|----------|---------|---------|
| `tsv_install_deps` | `false` | run the pacman/pip steps |
| `tsv_force_restart` | `false` | restart even when nothing changed |
| `tsv_keep_backups` | `5` | backup folders kept per device |
| `tsv_ntp_wait` | `180` | `-t`: seconds to wait for NTP before giving up |
| `tsv_wait_for_timesync` | `false` | add `After=time-sync.target` to the unit |
| `tsv_restart_sec` | `5` | systemd `RestartSec` — delay before the first retry |
| `tsv_restart_steps` | `5` | `RestartSteps`; `0` disables the backoff |
| `tsv_restart_max_delay` | `60` | `RestartMaxDelaySec`, the ceiling of the backoff |
| `tsv_files` | 4 modules | what gets installed |

## How the unit keeps the door alive

Nothing else runs on these boxes, so the daemon must never end up stopped.
The template is built around that:

```ini
After=network.target
StartLimitIntervalSec=0

Type=simple
Restart=always
RestartSec=5s
RestartSteps=5
RestartMaxDelaySec=60s
```

* **`Restart=always`, not `on-failure`.** `TsvAccessModule.__main__` catches
  every exception, so before this the process exited `0` on a crash and
  systemd, seeing a clean exit, never restarted it. The daemon now exits `1`
  on failure as well, but the unit no longer depends on that.
* **`StartLimitIntervalSec=0`.** The old `StartLimitBurst=3` meant three
  failures within ~15s (at `RestartSec=5s`) put the unit in `failed` for good
  — no further retries, manual `systemctl reset-failed` required. On an
  unattended terminal that is the worst possible outcome.
* **Backoff instead of hammering.** Without a start limit a permanently broken
  config would reconnect to the database every 5s forever. `RestartSteps`
  walks the delay 5s → 60s, so transients recover fast and real faults stay
  quiet. **Needs systemd ≥ 254** — the fleet is on 255. On anything older the
  unit will not load at all; set `tsv_restart_steps: 0` for such a device.
* **No `network-online.target`.** These units bring wifi up with `netctl-auto`,
  where the wait can hang and stop the service from starting at all — see
  `../resources/caveats.txt`. The daemon waits for the network itself and
  shows the yellow light meanwhile, so the dependency bought nothing and cost
  startups.

Not covered: a process that **hangs** rather than exits still looks healthy to
systemd. That needs `Type=notify` + `WatchdogSec` and `sd_notify` calls in
`runDeamon()`.

## Backups and rollback

Each run leaves `/opt/TSVAccess/backup/<timestamp>/` on the device holding the
modules that were running before. Rollback is a manual copy:

```bash
ssh alarm@tsvaccess3
sudo cp /opt/TSVAccess/backup/20260930-101500/*.py /opt/TSVAccess/
sudo systemctl restart tsvaccess
```

Timestamps come from **this machine's** clock, not the Pi's — the terminals
have no RTC and can be badly wrong before NTP syncs.

## Adding a device

1. add it under `all.children.tsvaccess.hosts` in `hosts.yml` with its
   `tsv_location`
2. put it in exactly one of `relais` / `leds`
3. add it to `extbuzzer` and/or `display` if it has them
4. `ssh-copy-id` to it
5. check `systemctl --version` is ≥ 254, or give it a `host_vars/<host>.yml`
   with `tsv_restart_steps: 0`
6. `ansible-playbook deploy.yml -K -l <host> --check --diff`

## Caveats

* The unit file is **managed** — hand-edits on a device are overwritten on the
  next run. Change `templates/tsvaccess.service.j2` or the host's variables
  instead.
* `host_key_checking` is on. A brand new device must be in `known_hosts`
  first; one `ssh alarm@<host>` does it.
* The dependency step is off by default on purpose. Turn it on after a fresh
  install or a Python upgrade, not routinely.
