# Smart Locker — Setup & Usage Guide (Raspberry Pi)

This guide is the setup and operating notes for the Smart Locker on a Raspberry Pi 4,
including a fully offline install.

---

## 1. What it is and how it runs

The Smart Locker is a small appliance for borrowing and returning equipment. A colleague
taps their NFC work card on a reader, then either taps an NFC sticker on the device (same
reader) or picks the unit on the touch screen. Everything is tracked in a local database;
nobody needs a login or the internet.

It runs on a **Raspberry Pi 4** as a self-contained kiosk:

```
Raspberry Pi 4 (Raspberry Pi OS, 64-bit) — no internet needed at runtime
  ├─ pcscd .................. the Linux service that talks to the ACR1252U NFC reader
  ├─ /mnt/locker ............ locker file share, mounted over the network (CIFS/SMB)
  ├─ smart-locker service ... the Python backend: a small web server on port 8000
  │                           plus a background listener for card taps
  └─ Chromium (kiosk mode) .. a fullscreen browser on the touch display, showing
                              http://localhost:8000 — this is what users see and touch
```

Three things are worth understanding up front:

- **No internet at runtime.** The Pi only needs the company LAN to reach the locker file
  share. Everything else runs locally. Installation comes from the USB stick, not the web.
- **The share is both source and destination.** The Pi imports catalog fields from
  `device-list.xlsx` and writes locker **Location** back into that same file.
  Download Excel (`smart_locker_data.xlsx`) is an on-demand snapshot.
- **The database stays on the Pi.** SQLite lives on the SD card. Do not put it on the
  network share — locking over CIFS is unreliable.

If your Pi will genuinely **never** touch a network except the locker share — not
even briefly, not even at your own desk — read Section 3 carefully before you do anything
else. Every "just apt install X" or "just pip install Y" instinct needs a different answer
in that scenario, and this guide is written for it.

---

## 2. Hardware you need

1. **Raspberry Pi 4** (2 GB RAM or more) with a **64-bit Raspberry Pi OS** SD card.
2. **The official Raspberry Pi 4 power supply (5V/3A, 15W, USB-C).** This matters more
   than it sounds like it should: the Pi 4 does **not** do USB-C Power Delivery
   negotiation — it needs a source that presents a plain, high-current 5V by default. Most
   phone/laptop chargers either cap around 1–2A or only unlock more current through a PD
   handshake the Pi never initiates. That's fine for the bare board with nothing plugged
   in, but once a USB hub, an NFC reader, and a touch display's touch controller are all
   drawing through the Pi's own USB rail, an under-specified supply is a real cause of the
   under-voltage warning icon, random reboots, or SD card corruption — especially at boot,
   when everything initializes at once. Don't substitute a phone charger once peripherals
   are attached, even temporarily.
3. **ACR1252U NFC reader** (USB).
4. The **Riverdi RVT101HVHNWCA0** 10.1" capacitive touch display (HDMI for video, USB-C
   for touch only). Capacitive touch works out of the box on Linux — no calibration step
   needed. **This display needs its own separate power supply** (a 7–14V DC barrel-jack
   input) — the video/touch connections do *not* power the panel or its backlight. Make
   sure you have that power adapter; it's easy to miss since it's not mentioned on the box
   as prominently as the HDMI/USB connections.
5. If your reader and display's USB-C touch connector need more USB-A ports than the Pi
   has free, a small **USB hub** works fine — the Pi's combined USB budget across all
   ports (1200 mA) comfortably covers a reader (~200 mA rated) plus a touch controller
   (well under 100 mA for this class of device) with a lot of headroom to spare. A
   bus-powered (no separate power adapter) hub is fine current-wise for this combination;
   just don't add other high-draw devices to the same hub. A **Delock 64272** (4-port,
   bus-powered) is a known-good example if you want a specific model to buy rather than
   picking one yourself.
6. NFC work cards (MIFARE Classic, Ultralight, NTAG, DESFire — any card with a UID).
   Cheap NTAG stickers on devices use the same reader (on-metal / ferrite tags on metal
   chassis).
7. Network access to the company locker share (wired Ethernet is most reliable) —
   **connected last**, after everything else is working. See Section 6.

**A note on the OS account password:** whatever you choose for the Pi's login, treat it
like any other credential on a device that will sit in a shared company location — avoid
anything that's a simple variation on the username or product name.

---

## 3. Two ways to install

**Fast path (recommended for production):** copy the project onto the Pi and run one script
that sets up everything. See **Section 3c**.

**Manual path (recommended the first time, to understand each piece):** do each step by
hand. See **Section 4**.

Either way, you finish by filling in a few secrets (encryption keys, the share login)
and enrolling your first card. But **first the Pi needs an operating system and an offline
install kit** — Steps 0 and 0b, below.

### The physical sequence, start to finish (read this first)

It's very easy to mix up "the SD card" and "a USB stick" — they are **two different
physical objects with two completely different jobs**, used at different times. Here's the
whole flow before the detailed steps, specifically to avoid that mix-up:

**Part A — entirely on your Windows PC. The Pi is not touched yet.**

1. Flash the SD card **once**, using Raspberry Pi Imager (Step 0, below). This SD card now
   contains the Pi's entire operating system. **You do not format it or touch it again**
   after this — it goes straight from the Imager into the Pi.
2. Still on your PC, with that SD card already set aside: build the offline wheelhouse and
   download the `pyscard` `.deb` (Step 0b, below).
3. Format **one ordinary USB flash drive** (just one — not the SD card, a completely
   different physical object) as exFAT, and copy the whole project folder plus the
   wheelhouse and the `.deb` onto it (also Step 0b). You only ever need this single stick;
   it plugs into any regular USB-A port on the Pi's side, not any special slot.

At the end of Part A you're holding two separate physical items: the flashed SD card, and a
USB stick full of files. Neither has touched the Pi yet.

**Part B — now, for the first time, the Pi gets involved.**

4. Put the flashed SD card into the Pi. Connect the display (with its **own** power
   adapter — not from the Pi), a temporary keyboard/mouse, and the Pi's official power
   supply. Power it on — this is the Pi's first-ever boot, straight to a normal desktop
   (Section 4.1).
5. Once you're looking at the Pi's desktop, plug the USB stick from step 3 into the Pi, and
   copy the project folder **from the USB stick onto the Pi's own disk** (also Section 4.1).
   This copy happens on the Pi itself, in its own file manager or terminal — not from
   Windows.
6. From this point on, every remaining command runs **on the Pi**, in a terminal there:
   installing packages, building the Python environment, filling in `.env`, running the
   app, and setting up kiosk autostart (Sections 4–5). The locker share is connected **last**
   (Section 6), once all of that is already working.

So: the SD card is written to exactly once, on your PC, before anything else happens. The
USB stick is created afterward, also on your PC, and its only job is handing files to the
Pi once the Pi already exists and is running its own OS from the SD card.

### Step 0 — Prepare the SD card (install Raspberry Pi OS)

A Raspberry Pi 4 ships with **no operating system** — you write one onto the SD card
yourself. Do this on any PC (including your work laptop) with the free **Raspberry Pi
Imager** (https://www.raspberrypi.com/software/); the Pi doesn't need to be present yet.

1. Download and install **Raspberry Pi Imager** from the link above (it's a normal
   Windows installer — download, run it, accept the defaults).
2. Insert your SD card into your PC (a card reader slot or a USB adapter) and open
   Raspberry Pi Imager.
3. **Choose Device:** Raspberry Pi 4.
4. **Choose OS → Raspberry Pi OS (other) → Raspberry Pi OS (64-bit) Full.**
   - *64-bit* matches what this project is built for (the Python packages have prebuilt
     64-bit wheels; 32-bit would force slow on-device compiles).
   - **Full, not the plain Desktop or Lite image** — this is the important call for a Pi
     that will *never* be online again after setup. Full bundles a broader set of
     software up front; Lite has no graphical desktop at all (the kiosk needs one to run
     Chromium), and once this Pi is offline for good, you lose the ability to
     `apt install` anything you forgot. Full's extra size is a one-time SD-card cost in
     exchange for that safety margin.
5. **Choose Storage:** your SD card (32 GB or larger).
6. Click the **⚙ gear icon ("Edit Settings")** before writing, and set:
   - a **hostname** (e.g. `smartlocker`),
   - **enable SSH** (useful for troubleshooting later even without internet — you can
     still SSH in over a direct Ethernet cable or the eventual company LAN),
   - a **username and password** (`install.sh` auto-detects whichever user owns the
     project folder, so any username works),
   - skip WiFi entirely if this Pi will truly never be online.
7. Click **Save**, then **Write**, and wait for it to finish (writes + verifies).

**Do not boot the Pi yet.** Go to Step 0b first — everything the Pi needs (packages,
project files) has to be staged *before* the Pi's first real boot at the deployment site,
since it will never be able to fetch anything itself afterward.

> Tip: current Raspberry Pi OS may run the desktop under Wayland. If the kiosk autostart
> misbehaves, switch to X11 with `sudo raspi-config` → *Advanced Options* → *Wayland* →
> *X11*, then reboot.

### Step 0b — Build your offline install kit (on your PC, before the Pi ever boots there)

Since this Pi will never reach the internet itself, every Python package and OS-level
dependency has to be fetched **once, on a machine that does have internet** (your Windows
PC is fine — you don't need Linux or matching hardware, see why below), then carried over
physically.

**1. Build the wheelhouse** (pre-downloaded Python packages):

```bash
# From the project root, in Git Bash (comes with Git for Windows):
deploy/install/build-wheelhouse.sh
```

This downloads every package in `requirements.txt` — except `pyscard`, see step 2 — as
prebuilt Linux/ARM64 wheels for **Python 3.13** (the version Raspberry Pi OS "trixie"
ships), using `pip`'s `--platform` cross-download flags. **This works even though your
PC is Windows/x86_64**: a `.whl` file is just a compiled, ready-to-install archive tagged
for a target platform — pip can fetch the right one for a *different* machine than the
one running pip, without compiling anything locally. Every package in `requirements.txt`
(including the C/Rust-extension ones — `cryptography`, `pydantic-core`, `uvloop`,
`httptools`, `websockets`, `watchfiles`, `SQLAlchemy`, `PyYAML`) publishes a
`manylinux`+`aarch64`+`cp313` wheel on PyPI, so this is verified, not a guess. The wheels
land in `deploy/wheelhouse/`.

> **Don't reuse a wheelhouse built before the move to Python 3.13.** A wheelhouse built
> for cp311 (older Pi OS images) will let pip partially install some packages and then
> fail mid-run on a trixie/Python-3.13 Pi — exactly the failure `install.sh`'s preflight
> guard is designed to catch loud. If you're unsure, delete `deploy/wheelhouse/*.whl` and
> re-run `build-wheelhouse.sh`.

**2. The `pyscard` `.deb` is downloaded automatically** — it's the one exception. `pyscard`
has **no** prebuilt Linux aarch64 wheel on PyPI at all (only Windows/macOS), so it can't
go through the wheelhouse. `build-wheelhouse.sh` downloads the **pinned** trixie package
(`python3-pyscard_2.2.2-1_arm64.deb`) into `deploy/system-packages/` for you; if that
exact file 404s on a future pool refresh, it falls back to scraping the pool for the
latest arm64 build. Pinning (not "latest") matters — the pool also carries `2.3.x`
builds for sid/forky that are NOT what trixie ships and could mismatch deps. If you
staged it by hand and want to confirm the version matches, full explanation is in
`deploy/system-packages/README.md`.

**3. Copy the whole project onto a USB stick:**

1. Plug the USB stick into your PC.
2. Open **File Explorer** (Windows key + `E`) and find the stick under **This PC** — it
   shows up as a drive letter, e.g. `E:`.
3. Right-click that drive → **Format...**
4. In the Format dialog, open the **File system** dropdown and pick **exFAT**. (If you want
   to check what it currently is first, right-click the drive → **Properties** shows the
   current file system.)
5. Leave **Allocation unit size** on its default. A **Volume label** is optional (e.g.
   `SMARTLOCKER` — makes it easier to recognize later, purely cosmetic).
6. Click **Start**. It'll warn you this erases everything already on the stick — confirm,
   and wait for it to finish (a progress bar, usually quick for a normal-sized stick).
7. Open the now-formatted drive and copy the entire `smart_locker` project folder onto it —
   drag-and-drop or copy/paste both work — **including** the `deploy/wheelhouse/*.whl` files
   from step 1 above and the `.deb` from step 2 above (they should already be sitting inside
   your local `smart_locker` project folder at those paths, so copying the whole folder
   picks them up automatically — no separate copy step needed for them).

*(Why a USB stick and not just the SD card directly: Raspberry Pi Imager writes two
partitions — a small `bootfs` that Windows can read/write, and the main Linux filesystem,
which Windows cannot see at all. Getting files onto that second partition has to happen
from the Pi's own side, once it's booted — a USB stick is the simplest way to hand files to
a machine you can't network yet.)*

**What if you boot the Pi before the USB stick is ready?** Nothing bad happens — the SD card
(with the OS) and the USB stick (with the project files) are completely independent. The SD
card alone is enough for the Pi to boot all the way to a normal desktop; the USB stick is
only needed *after* that, for Section 4.1's file copy. If you boot first and prepare the
stick later, you'll just be looking at a bare Raspberry Pi OS desktop with no project on it
yet — plug the stick in and pick up at Section 4.1 whenever it's ready. (You may see a
one-time first-boot setup wizard asking about locale/updates/WiFi — since you already set
hostname and user via the Imager's settings gear, you can click through it, skipping WiFi
and "check for updates" since this Pi stays offline.)

Now you're ready to boot the Pi for the first time — Section 4.

---

### 3a. Understanding the `deploy/` files

Before running anything, here's what each file in `deploy/` actually does and when it gets
used — this trips people up because most of them are only ever invoked *indirectly*, by
`install.sh`.

| File | What it is | When it's used |
|---|---|---|
| `.env.pi.example` | Environment template pre-filled for the Pi (share paths, etc.) | You manually copy it to `.env` and fill in your keys — Section 4.4 |
| `install/install.sh` | The one-shot provisioner — packages, venv, service, mount scaffolding, kiosk autostart | You run it once, as root, on the Pi — Section 3c |
| `install/build-wheelhouse.sh` | Downloads Python packages as offline wheels **and** auto-downloads the `python3-pyscard` `.deb` | You run it **once, on your PC**, before ever touching the Pi — Step 0b |
| `wheelhouse/` | Where those downloaded `.whl` files sit | Read automatically by `install.sh`/`update.sh` — you never touch it directly |
| `system-packages/` | Holds the `python3-pyscard` `.deb` (auto-filled by `build-wheelhouse.sh`, see Step 0b) | Read automatically by `install.sh` if offline; installed via plain `apt` if online |
| `systemd/smart-locker.service` | Defines the backend as a systemd service (auto-restart, boot-start) | Installed by `install.sh`; started manually the first time — Section 5 |
| `install/sudoers-smart-locker` | Grants the app account passwordless sudo for *only* restarting its own service, running updates, `systemctl poweroff`, and `/usr/bin/date -u -s @[0-9]*` (browser clock sync) | Installed by `apply-sudoers.sh`; powers **Software Update**, **Shut down**, and automatic offline clock sync — Section 9 |
| `install/apply-sudoers.sh` | Renders the sudoers template to `/etc/sudoers.d/smart-locker` after `visudo -cf` | Called by `install.sh` and `update.sh`; SSH once on an existing Pi if Shut down or clock sync lacks the rule |
| `install/update.sh` | Applies `smart_locker_update.zip` (or legacy `locker-updates/`) from USB or `/mnt/locker` (backup + `.env` merge + DB migrate + health-check + auto-rollback) | Runs later, whenever you ship an update — Section 9 |
| `kiosk/start-kiosk.sh` | Launches Chromium fullscreen once the backend is up | Installed by `install.sh`; runs automatically at every graphical login — Section 5 |
| `kiosk/smart-locker-kiosk.desktop` | The autostart entry that triggers `start-kiosk.sh` | Installed by `install.sh` into the app user's autostart folder |
| `mount/fstab.snippet` | The `/etc/fstab` line template for the CIFS mount | You copy/edit it by hand — Section 6 (done **last**) |
| `mount/cifs-credentials.example` | Template for the locker share's login, stored root-only | You copy/edit it by hand — Section 6 |
| `PI-VALIDATION-CHECKLIST.md` | A sign-off checklist for things a no-hardware simulation can't test (real reader, real GPU, real network share) | Run through once, after the Pi is fully set up |
| `README.md` | A short technical index of this table, for quick reference without opening this guide | Reference only |

None of these files need to be understood in isolation before you start — `install.sh`
wires almost all of them together automatically. This table is here for when you want to
know *why* something exists or *where* a given piece of behavior comes from. A few of them
deserve more explanation than a one-line table cell:

**`install/install.sh`** is the single script that does almost everything in Section 4 for
you. Read top to bottom, it: (1) installs OS packages if online, or checks they're already
present if offline; (2) installs `python3-pyscard` — via `apt` if online, or by finding and
`dpkg -i`-ing the `.deb` you staged in `system-packages/` if offline; (3) creates the venv
with `--system-site-packages` and installs everything else from `wheelhouse/`; (4) enables
`pcscd`; (5) copies `systemd/smart-locker.service` into place with your actual username/
paths substituted in, and enables it (but doesn't start it yet — that needs `.env` filled
in first); (6) installs the sudoers rule that lets the app restart itself for updates
and power off from the admin panel; (7)
creates `/mnt/locker` and the credentials-file skeleton (but does **not** mount it — that's
a manual step, done last, in Section 6); (8) installs the kiosk autostart entry. It's
idempotent — re-running it after you've already done some steps by hand won't break
anything, it just skips what's already in place.

**`install/build-wheelhouse.sh`** is the one script in this list you run somewhere other
than the Pi — on your Windows PC, in Step 0b, before the Pi even boots. It has nothing to
do with the Pi's own filesystem; it just downloads files to `deploy/wheelhouse/` inside
your local copy of the project, which you then carry over via the USB stick.

**`install/update.sh`** is what actually runs, weeks or months later, when you ship a new
version. You never run this by hand during initial setup — it's what the admin panel's
**Software Update** button calls (via the sudoers rule from `install.sh`). On your laptop run
`python -m scripts.package_update --dest D:\\` (or copy `smart_locker_update.zip` to the
`/mnt/locker` shared folder), plug the stick into the Pi if using USB, and tap the
button.

**Why is `PI-VALIDATION-CHECKLIST.md` a separate file instead of being folded into this
guide?** Two reasons: (1) it's a different *kind* of document — a fill-in-the-blanks
sign-off sheet with Pass/Fail boxes, a signature line, and a date, meant to be checked off
once per physical Pi you deploy, not read once like a tutorial. If you build five of these
kiosks, you'd fill out five checklists against the same one `GUIDE.md`. (2) It specifically
covers the handful of things that *can't* be verified any other way than physically testing
the real hardware (a real card tap, real screen smoothness, a real network share) — folding
it into the guide would bury that "these specific things still need a human to physically
check" signal inside hundreds of lines of setup instructions instead of giving it its own
clearly-scoped, physically-holdable page.

---

### 3b. What files actually need to go on the Pi

Not everything in this repository belongs on the appliance. If you're copying the project
folder by hand, here's the real split:

| Goes on the Pi | Stays off (dev-only, or created fresh) |
|---|---|
| `smart_locker/`, `config/`, `scripts/`, `deploy/` | `venv/` — not portable, see the note below |
| `requirements.txt`, `GUIDE.md`, `README.md`, `PROJECT-NOTES.md` | `.env` — the Pi gets its own from `deploy/.env.pi.example` |
| | `smart_locker.db` / `.db-wal` / `.db-shm` — the Pi creates its own via `scripts.init_db` |
| | `tests/` — optional, only needed if you want to run the test suite somewhere |
| | Anything gitignored: `logs/`, `.pytest_cache/`, `venv/` — never part of the shipped app |

**Why you can't just copy `venv/` instead of building the wheelhouse:** a venv isn't
portable code — it's a thin wrapper tied to the *exact* OS, CPU architecture, and Python
build it was created against, including any compiled extensions (like `cryptography`'s C
code) installed into it. A venv built on your Windows PC contains **Windows** binaries,
which cannot run on Linux at all, let alone the Pi's ARM64 chip specifically — copying it
over wouldn't fail loudly, individual imports would just be the wrong binary format. A
wheel file, by contrast, genuinely *is* portable to any machine matching its platform tag —
that's its whole design purpose. `install.sh` creates the venv **once**, the first time it
runs (and always gets the absolute paths right), then installs *into* it from the
wheelhouse instead of the internet — so you get "no waiting on package installation"
without the portability problem. Re-running `install.sh` later reuses that same venv
rather than rebuilding it from scratch — it only recreates the venv if it's missing, or if
it predates the `--system-site-packages` flag pyscard needs (detected automatically).

### 3c. Fast path — the install script

Get the project onto the Pi first — see Section 4.1 for exactly how (USB stick, since the
Pi's own filesystem isn't reachable from Windows). Once it's at e.g.
`/home/locker/smart_locker`, run:

```bash
sudo bash deploy/install/install.sh
```

> **ALWAYS use `sudo bash deploy/install/install.sh`.**
> Never `sudo deploy/install/install.sh` and never `sudo ./deploy/install/install.sh`
> until after the first successful bash run. Copying via exFAT from Windows strips the
> executable (`+x`) bit; without it, sudo prints:
> `sudo: deploy/install/install.sh: command not found`.
> `bash <script>` ignores the +x bit. After a successful install the script re-chmods
> itself, so a later `sudo ./deploy/install/install.sh` also works.

This is safe to re-run. It installs the system packages (including `python3-pyscard`
directly via apt if online, or via the `.deb` you staged in `deploy/system-packages/` if
not — see Section 3a), builds the Python environment (with `--system-site-packages` so it
can see the apt-installed `pyscard`, and from the offline wheelhouse if present), enables
the NFC service, installs the auto-start service and the kiosk browser, and scaffolds the
share mount (but does **not** connect it — that's Section 6, done last). When it finishes it
prints the few manual steps that remain (filling `.env`, enrolling a card). Those are
covered below.

Then jump to **Section 4.4** (keys & `.env`), **4.5**–**4.6** (database, admin card),
**4.7** (test run), and **Section 5** (kiosk autostart). Section 6 (locker share, real device
data) comes **last**, once everything else is verified working.

---

## 4. Step-by-step setup (manual)

These steps assume a terminal on the Pi and the project at `~/smart_locker`. **Notice what's
*not* here:** connecting the locker share and importing real device data — that's Section 6,
deliberately done last, after the kiosk itself is proven working. This matches how the
share typically gets provisioned in practice: IT connects it once everything else is ready,
not before.

**Manual (this section) vs. fast path (Section 3c) — pick ONE, not both.** `install.sh`
(the fast path) does everything in 4.2–4.3 and part of Section 5 for you, automatically, in
one script. Section 4 is the *same work*, broken into individual commands you type yourself
— useful the first time, so you understand what's actually happening and can fix any one
piece without re-running the whole thing. If you're following Section 4 manually, you never
need to run `install.sh` at all — it's a shortcut for later re-installs or additional units,
not a required prerequisite.

**If you make a mistake partway through:** almost everything below is safe to just re-run —
`apt`/`dpkg` installs, `python3 -m venv`, `pip install`, and `scripts.init_db` are all
harmless to repeat. The one genuinely destructive step is re-running `scripts.init_db` on a
database that already has real data in it (Section 4.5 explicitly calls this out). If
something feels badly broken and you're not sure what state you're in, the true reset button
is cheap: re-flash the SD card from Raspberry Pi Imager (Step 0) and start over — you lose
nothing except retyping these commands, since the offline install kit on your USB stick is
untouched and reusable as-is.

### 4.1 Get the code onto the Pi

Boot the Pi for the first time (with a temporary keyboard/mouse and the display connected —
the display needs its own power supply plugged in too; see Section 2). Once you're at the
desktop:

1. **Open a terminal.** On Raspberry Pi OS's default desktop, look for a black terminal-
   screen icon in the taskbar (top or bottom of the screen), or open the application menu
   (the Raspberry Pi icon, top-left) → **Accessories** → **Terminal**. A window opens with a
   command prompt — this is bash, the same shell used throughout this guide.
2. Plug in the USB stick you prepared in Step 0b. Give it a couple of seconds to auto-mount.
3. Confirm you can see it and find its exact path:
   ```bash
   ls /media/*/*
   ```
   This lists what's inside your home folder's auto-mounted drives — you should see your USB
   stick's name as one of the folders, and the `smart_locker` project folder inside it.
4. Copy the whole project folder into your home directory (adjust the path below to match
   exactly what step 3 showed you — the `*` wildcards usually work as-is if this is the only
   USB stick plugged in):
   ```bash
   cp -r /media/*/*/smart_locker ~/smart_locker
   ```
5. Move into the project folder — **every command in the rest of this guide assumes you're
   sitting in this directory**:
   ```bash
   cd ~/smart_locker
   ```
   Confirm you're in the right place and can see the project files:
   ```bash
   pwd    # should print /home/<your-username>/smart_locker
   ls     # should list smart_locker/, config/, scripts/, deploy/, requirements.txt, ...
   ```

(Files app drag-and-drop works identically to steps 2–4 if you prefer a GUI over typing —
just end up with the project at `~/smart_locker` either way.)

### 4.2 System packages and the NFC reader

The NFC reader talks to Linux through the **PC/SC daemon** (`pcscd`) plus the CCID driver.
You also need the CIFS tools (for the share mount, connected later), Chromium (for the kiosk
display), and `python3-pyscard` (the reader's Python bindings — see Section 3a for why this
comes from a `.deb`, not pip). Run these from the terminal, still inside `~/smart_locker`:

```bash
sudo dpkg -i deploy/system-packages/python3-pyscard_*.deb
sudo apt install -y pcscd pcsc-tools libccid cifs-utils chromium unclutter curl python3-venv
sudo systemctl enable --now pcscd
```

Since this Pi has no internet, that `apt install` line will fail unless these packages were
already present on the Full image (they usually are — Chromium and the CIFS/PCSC tools are
common enough to ship on Full) or you've separately staged their `.deb`s the same way as
`pyscard`. If something's missing, `install.sh` prints a clear warning naming exactly what,
rather than failing silently.

Plug in the ACR1252U and confirm Linux sees it:

```bash
pcsc_scan          # should list "ACS ACR1252..."; press Ctrl-C to stop
```

If it isn't listed, see **Section 9 (Troubleshooting)**.

### 4.3 Python environment

```bash
python3 -m venv --system-site-packages venv
source venv/bin/activate
pip install --no-index --find-links deploy/wheelhouse -r <(grep -vi '^pyscard' requirements.txt)
```

`--system-site-packages` is what lets this venv see the `python3-pyscard` you installed at
the system level in 4.2 — a plain `python3 -m venv venv` would be fully isolated and
wouldn't see it. `--no-index --find-links deploy/wheelhouse` tells pip to install from the
wheels you staged in Step 0b instead of reaching out to PyPI (which it can't reach anyway).
This creates the venv as a new `venv/` folder *inside* `~/smart_locker` — you should now see
it if you run `ls`.

**Important: `source venv/bin/activate` only applies to the current terminal window.** If
you close this terminal (or reboot) and open a new one later to keep working through the
rest of this guide, `python`/`pip` will silently go back to meaning the *system* Python,
which doesn't have any of these packages — commands will fail or behave strangely rather
than clearly erroring. Every time you open a fresh terminal to run a `python -m scripts...`
or `python -m smart_locker.app` command from this guide, first run:
```bash
cd ~/smart_locker && source venv/bin/activate
```
(You'll know it worked because your prompt gets a `(venv)` prefix.)

Verify the reader is reachable from Python:

```bash
python -c "from smartcard.System import readers; print(readers())"
# Expected (reader plugged in):
# ['ACS ACR1252 Dual Reader PICC 0', 'ACS ACR1252 Dual Reader SAM 0']
```

An empty list `[]` means the reader isn't plugged in or `pcscd` isn't running.

### 4.4 Encryption keys and the `.env` file

The system encrypts every card UID. Generate the two keys:

```bash
python -m scripts.generate_key
```

Create your `.env` from the Pi template, then paste the keys into it:

```bash
cp deploy/.env.pi.example .env
nano .env          # paste SMART_LOCKER_ENC_KEY and SMART_LOCKER_HMAC_KEY
```

The template already points the Excel paths at /mnt/locker (`/mnt/locker/...`, connected
later in Section 6) and keeps the database local. Adjust the
`SMART_LOCKER_SOURCE_EXCEL_PATH` filename to match your real workbook. **Keep `.env`
secret** — it holds the encryption keys (it is already gitignored).

**Every line in `.env`, explained** (the full authoritative reference, with every default,
is Section 11 — this is the same information, walked through in the order it appears in
`deploy/.env.pi.example`):

- `SMART_LOCKER_ENC_KEY` — the AES-256-GCM key. Every card UID is encrypted with this
  before it touches the database. You just generated it above; paste it in as-is.
- `SMART_LOCKER_HMAC_KEY` — a *separate* key used to compute a one-way fingerprint of each
  card UID, so the app can look up "have I seen this card before?" by comparing
  fingerprints, without ever decrypting every stored UID to check. Also just generated.
- `SMART_LOCKER_DB_PATH` — where the SQLite database file lives. Leave this pointing at the
  Pi's local disk (the template already does) — never move it onto the locker share.
- `SMART_LOCKER_READER_NAME` — a text filter used to pick the right reader if more than one
  PC/SC device is plugged in. `ACR1252` (the default) matches the ACR1252U; you shouldn't
  need to touch this unless you use a different reader model.
- `SMART_LOCKER_SESSION_TIMEOUT` — seconds of no touch before a session auto-ends (120 by
  default = 2 minutes). Purely a UX/security tradeoff; change it if 2 minutes feels wrong
  for how people actually use the kiosk.
- `SMART_LOCKER_MAX_BORROWS` — how many devices one person can have checked out at once
  before Borrow refuses further items (15 by default). Existing installs: change
  `SMART_LOCKER_MAX_BORROWS=5` to `15` in `.env` (`update.sh` preserves `.env`), then
  restart `smart-locker`.
- `SMART_LOCKER_API_HOST` / `SMART_LOCKER_API_PORT` — what address/port the backend listens
  on. `0.0.0.0:8000` (the default) means "every network interface, port 8000" — this is
  what lets you reach `http://<pi-address>:8000/dashboard` from another computer on the
  same network. You almost never need to change this.
- `SMART_LOCKER_SOURCE_EXCEL_PATH` — the company device master list to **import from** the share.
  Empty disables automatic import entirely. Point this at the real filename once you know
  it (Section 6.2) — until then it can stay as the template's placeholder.
- `SMART_LOCKER_SOURCE_SYNC_INTERVAL_MINUTES` — minutes between automatic re-imports from
  the share (default `5`, minimum `1`). Startup import and admin **Sync Source** still run.
  CIFS/SMB paths are polled because inotify cannot see remote writes; local paths also use
  a file watcher for prompt updates.
- `SMART_LOCKER_LAST_SYNC_PATH` — JSON snapshot for the admin "Last sync" line. Empty
  stores `last_sync.json` next to the SQLite database (local disk, not the share).
  `update.sh` keeps that file across code swaps.
- `SMART_LOCKER_PUBLIC_URL` — this Pi as other PCs see it, e.g. `http://192.168.1.10:8000`.
  Together with the next line, startup writes a double-click launcher on the share.
- `SMART_LOCKER_DASHBOARD_SHARE_PATH` — folder on the share (or a `.html` path) for
  `dashboard.url`. Empty skips the launcher. After `update.sh`,
  set these in the live `.env` (the incoming tree does not overwrite `.env`).
- `SMART_LOCKER_PHOTO_INPUT_PATH` — a folder (can be on the share or local) the app scans for
  device photos, matched by filename to the device model. Empty disables photo import
  entirely.
- `SMART_LOCKER_KEEP_BACKUPS` — how many old code+database backup pairs `update.sh` keeps
  under `./backups` before deleting the oldest. `5` by default.

*(This is a different file from the repo-root `.env.example` you may have used for
development — that one has empty/local defaults meant for a Windows dev machine with no
locker share and no update mechanism. Always use `deploy/.env.pi.example` on the Pi.)*

### 4.5 Initialize the database

```bash
python -m scripts.init_db
# Expected: Database initialized successfully.
```

This creates `smart_locker.db` with four tables: `users`, `registrants`, `devices`,
`transaction_logs`.

### 4.6 Enroll your first (admin) card

With the reader plugged in:

```bash
python -m scripts.enroll_card --name "Your Name" --role admin
```

When you see `Place card on reader...`, tap your card and hold it steady for 1–2 seconds.
The card UID is masked in the output (e.g. `A1****D4`) and stored encrypted — only admins
can ever decrypt it. Enroll regular users the same way with `--role user`.

To bind a sticker to a locker device after Register Device (optional CLI; the admin panel
**Register Device** is the usual path):

```bash
python -m scripts.enroll_device_tag --pm PM-001
# or without a reader:
python -m scripts.enroll_device_tag --pm PM-001 --uid AABBCCDD
```

### 4.7 Run it (test before making it permanent)

```bash
python -m smart_locker.app
```

You'll see the backend start, the NFC reader come up, and the web server bind to port 8000.
Open `http://localhost:8000` in a browser on the Pi to see the kiosk UI. Press `Ctrl+C` to
stop. (Use `python -m smart_locker.app --cli` for a console-only NFC loop with no web UI.)
At this point there's no real device data yet — that's expected, it comes in Section 6.

When that works, make it permanent — Section 5.

---

## 5. Run as a kiosk appliance (autostart on boot)

In production the Pi should boot straight into the kiosk with no keyboard. Two pieces do
this, and `deploy/install/install.sh` sets up both:

1. **The backend service** (`smart-locker.service`) — starts the web server + NFC listener
   on boot and restarts it automatically if it ever crashes.
2. **The kiosk browser** (`start-kiosk.sh`, launched by an autostart entry) — opens Chromium
   fullscreen at `http://localhost:8000` on the touch display once the desktop logs in.

**No keyring password prompt.** The desktop auto-login types no password, so the GNOME login
keyring is never unlocked — anything that asks it for a secret (Chromium's password store,
anything using libsecret) would draw an **Unlock Login Keyring** dialog over the kiosk, with
no keyboard to answer it. `install.sh` hides the `gnome-keyring-pkcs11` / `gnome-keyring-secrets`
/ `gnome-keyring-ssh` autostart components for the kiosk user (`~/.config/autostart/*.desktop`
with `Hidden=true` + `X-GNOME-Autostart-enabled=false`) and deletes any stale
`~/.local/share/keyrings/*.keyring`; `start-kiosk.sh` re-applies the same suppression at every
login and starts Chromium with `--password-store=basic --use-mock-keychain
--disable-encryption` and `GNOME_KEYRING_CONTROL=""`. `update.sh` does the same best-effort
after a successful update. Every write under `/home/<user>` runs **as that user**, never as
root (the home directory is user-owned, so a planted symlink must not redirect a privileged
write). The first in-place update that ships this still runs the *old* `update.sh` file, so
that Pi is fixed by `start-kiosk.sh` at its next graphical login — `update.sh` refreshes the
overrides from the next update onward.

If you used the fast path, both are already installed. Start the backend and reboot to test
the full cold-boot experience:

```bash
sudo systemctl start smart-locker
sudo reboot
```

After the reboot the Pi should come up directly into the fullscreen kiosk. Useful commands:

```bash
systemctl status smart-locker        # should say: active (running)
sudo systemctl restart smart-locker  # restart the backend
journalctl -u smart-locker -f        # follow the backend log live
```

**Boot to the desktop automatically:** make sure Raspberry Pi OS auto-logs into the desktop
session for your kiosk user (`sudo raspi-config` → *System Options* → *Boot / Auto Login* →
*Desktop Autologin*). The kiosk autostart entry runs in that session.

**Display orientation (Riverdi):** the capacitive touch works out of the box. If the picture
is rotated, set the display rotation in `/boot/firmware/config.txt` (e.g. `display_rotate=`
or a `video=` line) and reboot.

At this point the kiosk is fully working end-to-end, just with no real device inventory yet
(the empty database from Section 4.5). That's intentional — **connect the locker share now**,
Section 6, typically once IT is ready to provision it.

---

## 6. Connect the locker share and load your real data (do this last)

Everything up to here works with **zero** network access. This section is the one place the
Pi needs the company network — and it's deliberately the *last* thing you set up, matching
how the share is usually actually provisioned (IT connects it once the appliance itself is
proven working, not before). The mount is a **soft dependency**: if the share is ever down
after this point, borrow/return keeps working from the local database — only import and Location write-back
pause until it's back (see Section 5's systemd unit comments, and Section 9).

### 6.1 Mount the locker share (CIFS)

The Pi mounts the locker file share at `/mnt/locker` (CIFS/SMB). On a Windows PC that is
whatever drive letter or UNC path IT mapped for this locker. Keep the Excel file and photos
in the **root of that share**, not inside a git working copy.

```
/mnt/locker/                    (same folder your PC sees as the locker share)
  device-list.xlsx          import — device master list
  photos/                       optional; filename = model, e.g. 87V.jpg
```

1. Create the mount point and a root-only credentials file (skip if `install.sh` already
   scaffolded these):

   ```bash
   sudo mkdir -p /mnt/locker
   sudo install -d -m 700 /etc/smart-locker
   sudo cp deploy/mount/cifs-credentials.example /etc/smart-locker/cifs-credentials
   sudo nano /etc/smart-locker/cifs-credentials      # real username / password / domain
   sudo chmod 600 /etc/smart-locker/cifs-credentials
   ```

2. Add the mount line to `/etc/fstab`. Copy the line from `deploy/mount/fstab.snippet` and
   replace `//SERVER/share` with the real share path and the `uid`/`gid` with the locker
   user's ids (`id <user>`):

   ```bash
   sudo nano /etc/fstab        # paste & edit the line from deploy/mount/fstab.snippet
   sudo systemctl daemon-reload
   sudo mount /mnt/locker
   ls /mnt/locker              # you should see the company files
   ```

The line uses `nofail` and `x-systemd.automount`, so the Pi still boots and the kiosk still
works even if the share is temporarily unreachable — it just can't import/export until the
share comes back.

### 6.2 Load devices from the Excel list

The company device master list lives on the share. **Sync does not put devices in the
locker.** It only refreshes catalog fields (name, type, serial, manufacturer, model,
calibration) for PMs that are **already** locker rows. Platz/Schrank is unused.

A device enters the locker when an admin uses **Register Device**: enter the **PM**
number (or pick the unit from the registerable list), pick a **slot** (slots may be shared), tap the NFC sticker. The Pi looks up that PM in
`device-list.xlsx` and copies name / type / manufacturer / model / serial / cal.
Unknown PM or share down → error, no ghost row.

```bash
# Preview catalog updates without writing:
python -m scripts.import_devices --file "/mnt/locker/device-list.xlsx" --dry-run

# Apply catalog updates for PMs already in the locker:
python -m scripts.import_devices --file "/mnt/locker/device-list.xlsx"
```

| Excel column | German | Maps to | Required? |
|---|---|---|---|
| Equipment | Equipment | `pm_number` | **Yes** — the device identifier |
| Category | Kategorie | `device_type` | No |
| Description | Beschreibung | `description` | No |
| Manufacturer | Hersteller | `manufacturer` | No |
| Type designation | Typbezeichnung | `model` | No |
| Serial number | Hersteller-serialnummer | `serial_number` | No |
| Calibration date | Datum der nächsten Kalibrierung | `calibration_due` | No |

If auto-detection picks the wrong column, override it, e.g.
`--pm-col "Equipment" --type-col "Kategorie"`. Re-importing is safe — devices are matched by
PM number. A re-import **never** inserts a locker row and **never** overwrites `locker_slot`,
`image_path`, `description`, `status`, or the current borrower. Catalog fields (name, type,
serial, manufacturer, model, calibration) still update. Barcode is not imported.

Once running as a service, this same catalog refresh also happens **automatically**: once on
startup, every 5 minutes (configurable), and on demand from the hidden admin panel. (See
Section 8 for why the live "watch the file" mode is off for network shares.)

### 6.3 Add device photos

Photos make the touch UI easier to use. Two ways to attach them — both copy the image into
`smart_locker/frontend/images/` and link it to the matching device(s):

```bash
# By PM number — list devices, then assign:
python -m scripts.update_device --list
python -m scripts.update_device --auto          # auto-match PM-001.jpg, PM-002.png, ...
python -m scripts.update_device --pm PM-042 --image scope.jpg --description "4-ch 500MHz scope"
```

Or drop images into the **photo folder** set by `SMART_LOCKER_PHOTO_INPUT_PATH`, named after
the device **model** (e.g. `87V.jpg` applies to every "87V" device). If that folder is on
the locker share, photos present at startup are applied automatically; photos added later are
picked up on the next restart or by re-running `update_device --auto`.

---

## 7. Day-to-day: how the kiosk is used

### Session flow (tap-and-go)

The **work card** is **tapped and removed** — it is not left on the reader. After login,
tap a **device sticker** on the same reader to borrow or return, or pick the unit on
the touch display. Do not present the sticker while the work card is still on the reader.

**Return without logging in:** on the idle screen, tap the NFC sticker of a **borrowed**
device. No work card is required. The kiosk shows a large overlay with the device name
and **Put in slot N**. An available (or unknown) sticker at idle does **not** borrow —
it still asks for a work card first.

1. **Tap your work card** → the reader reads the UID → the system authenticates you → the
   scan-first main menu appears.
2. **Tap the NFC sticker on the device** (auto borrow/return) **or** open **Locker**
   (what's in / what's out) or **Return** on screen. After both a borrow and a return,
   the same slot overlay appears — **Take from slot N** on borrow (with the PM badge and
   any calibration warning), **Put in slot N** on return (with the PM badge). The session
   stays open so several devices can be tagged in one login.
3. **The session ends** via the **End Session** button, a **work-card tap** (a device
   sticker does not log you out), or the **inactivity timeout** (120 seconds of no touch —
   a silent security backstop).

### The screens

- **Idle** — animated NFC ring, "Tap your card", live clock, a "Register your card" entry.
  A borrowed device sticker returns it here (slot overlay). An available sticker asks
  for a work card first.
- **Register (self-service)** — search and pick your approved name, then tap your card to
  enrol it under that name.
- **Authentication failed** — red "Card Not Recognized", auto-returns to idle. A bound
  **available** device sticker at idle is **not** this screen — it asks you to tap your
  work card first. A **borrowed** sticker at idle returns the device.
- **Main menu** — welcome + name; **Tap the device** to borrow or return; **Locker**
  (what's in · what's out) and **Return** (*or pick on screen*); **End Session**.
- **Locker** — availability overlay: every locker device by slot, tagged **IN** / **OUT**
  / **YOURS** / **MAINT**, with **PM number** on the card. Screen-pick borrow still
  works for units without a sticker. A sticker tap still auto-intents and refreshes
  this grid.
- **Return** — the same grid (PM on each card), with your own borrowed items highlighted.
  Confirming a return shows the slot overlay.
- **Device detail** (overlay) — photo, PM, type, serial, and a confirm button.
- **Borrow/Return slot** (overlay) — after any successful borrow **and** return: a
  **BORROWED** / **RETURNED** badge, device name, PM badge, **Take from slot N** /
  **Put in slot N**, and — on borrow — any calibration warning. Auto-closes after 4 s;
  tap anywhere to continue.
- **Inactivity warning** (overlay) — a countdown with a "Stay Active" button.
- **Hidden admin panel** (overlay) — opened by tapping the idle clock 5 times. Shortcuts for
  Locker, Return, **Sync source**, Register user, **Register Device**, **Export to Excel**,
  **Software Update**, **Stop system**, **Shut down**, End Session.

### The rules

- **Borrow limit:** each user can hold up to `SMART_LOCKER_MAX_BORROWS` devices (default 15).
- **Returns:** on the idle screen, anyone can return a borrowed device by tapping its
  sticker (the log keeps the original borrower). While logged in, only the borrower can
  return their own device; an admin can return any device on anyone's behalf (the log
  records both people). After every successful return the kiosk shows where to put it.
- **Open-access locker:** there is no physical lock — the system tracks *who has what*.

### Hidden operator access (do not put this on a user-facing poster)

These are unpublished on purpose. Anyone who can touch the kiosk screen or reach the
Pi on the LAN can use them — the lock is **physical access**, not a password.

**Admin panel on the kiosk**

1. Be on the idle screen — the one that says **TAP YOUR CARD**, with the live clock.
2. Tap the **clock** (the time/date at the top) **five times within eight seconds**.
3. The dark admin overlay slides in. The kiosk signs in as the **first enrolled admin**
   in the database — no card tap. If no admin has been enrolled yet, the panel cannot
   open (`POST /api/admin/session` returns "no admin").
4. What the buttons do:
   - **Locker / Return Screen** — jump into the availability overlay or return grid as that admin.
   - **Sync Source** — first tap *previews* Excel changes from the share; second tap *applies* them.
   - **Register User** — type any name, then tap a card (skips the approved-name list).
     After success, timeout, or cancel the kiosk returns to idle; the next
     work-card tap logs that user in (a leftover admin session must not
     treat the tap as logout).
   - **Register Device** — add a locker unit: **PM + slot + NFC tap** (catalog
     comes from Excel). Existing rows can bind / unbind / change slot. The list shows
     **name + PM** (and slot).
   - **Export to Excel** — download a snapshot of devices / transactions / users.
   - **Software Update** — plug in the USB stick (`smart_locker_update.zip` from
     `python -m scripts.package_update`, or drop `smart_locker_update.zip` in `/mnt/locker`),
     then apply. Full-screen overlay, then the kiosk
     reloads. Do not copy onto `/home/locker/smart_locker` in the file manager.
   - **Stop system** — close Chromium, then stop the `smart-locker` service. An
     explicit `systemctl stop` stays stopped under `Restart=always`; the Pi stays
     powered on and comes back on the next boot. Confirm first.
   - **Shut down** — `systemctl poweroff` the Pi. Confirm first. Needs the sudoers
     drop-in (see Section 9 if the button errors after a first update).
   - **End Session** or **X** — close the panel and return to idle. Both end
     the admin session so a leftover overlay session cannot check a tool out.
5. Tap the clock five times again to toggle the panel if it is still on the idle screen.

**Dashboard and health (any PC on the same network)**

| What | URL |
|---|---|
| Inventory / Locker / Display; all dashboard endpoints public; 5-tap clock opens the overlay | `http://<pi-address>:8000/dashboard` |
| Is the appliance alive? | `http://<pi-address>:8000/api/health` |
| Kiosk UI (only needed if Chromium is not already fullscreen) | `http://localhost:8000/?lite` on the Pi |

`<pi-address>` is the Pi's LAN IP (`hostname -I` on the Pi, or the address IT assigned).

---

## 8. Excel, the locker share, and the dashboard

The web dashboard shows live locker data; the Excel workbook on the share remains the source
catalog and receives Location write-back.

### How the locker reads Excel

The Pi does not keep Excel open. On each import it copies the `.xlsx` to a temp file, then
reads that copy (`openpyxl`). If someone has the workbook open on a PC, the copy still
usually succeeds.

1. `.env` names the file:

   `SMART_LOCKER_SOURCE_EXCEL_PATH=/mnt/locker/device-list.xlsx`

   That is the master list sitting in the locker share root. Change the filename in `.env`
   if yours is different.

2. Import runs when the service starts, every 5 minutes (`SMART_LOCKER_SOURCE_SYNC_INTERVAL_MINUTES`),
   and when you use **Sync Source** in the admin panel. Linux cannot see "file changed"
   events for a file another computer wrote on a CIFS share, so CIFS is polled; local files
   also use a file watcher.

3. Sync **never inserts** locker devices. It updates catalog fields for PMs already
   in SQLite. A device enters the locker only via admin **Register Device**
   (PM + slot + NFC; slots may be shared). Platz/Schrank is unused.

4. After that import, the Pi writes **Location** for locker PMs
   back into the same workbook (available → `Locker`, borrowed → the borrower's
   name). Other columns and sheets are left alone. If someone has the file open
   in Excel, the write is skipped and retried on the next borrow/return or
   sync — the kiosk keeps running. **Do not edit Location in Excel**
   for locker devices; the Pi owns that cell. Add new PMs and fix catalog
   columns (name, type, manufacturer, model, serial, calibration) in Excel as usual.

5. Values in **Location** that are not locker/cabinet locations are treated as person
   names and become the self-register list. Names that leave Location are removed.

Re-import matches devices by PM number. It leaves `locker_slot`, `image_path`,
`description`, `status`, and the current borrower alone. Catalog fields still update.
Excel never inserts a locker row. After import, the Pi writes locker Location
back into the sheet.

**Web dashboard** — open `http://<pi-address>:8000/dashboard` from any browser on the
network. Public GET **Inventory** (live `device-list.xlsx`, search/sort) and **Locker**
stay unauthenticated. On **Inventory**, click any owner cell for a **non-locker** PM to
change it (confirm writes Excel `Location` directly; share down errors the Inventory tab
only), while locker-registered PMs are read-only on both the **Inventory** and **Locker**
tabs. **Locker** shows SQLite slot/status/borrower (read-only on the main tab) plus
Tagged / No tag, and **Display** shows what the Riverdi is displaying (view only). Kiosk
colours, desktop cursor and scroll. Tap the dashboard clock **5× within 8 s** to open all
registered users (showing Card Enrolled / Pending Card / Inactive badges, borrowed count,
per-row **Rename**, **Role**, **Deactivate** / **Reactivate**, and permanent **Delete**),
the last 500 transactions (a **PM Number** column honoring `SMART_LOCKER_ASSET_LABEL` plus
a live search filter over PM number, device, user, and type), and Locker Devices
management (**Unbind**, **Slot**, **Owner** — which updates SQLite first, auto-creating a
cardless "Pending Card" user when needed, logs borrow/return transactions, mirrors Excel
`Location`, and offers a one-click **Return to Locker (Available)** button — and **Delete
Device**). Card and NFC sticker binding happen at the touch-screen kiosk (**Register
User** / self-service **Register your card** and **Register Device**). Opening
`/dashboard` from any PC or phone also automatically synchronizes
the offline, RTC-less Pi's clock (`POST /api/system/time-sync` on load, every 15 minutes,
and on tab focus; drifts beyond ±5 s run `sudo -n /usr/bin/date -u -s @<epoch>` or update
the in-memory clock offset) and re-fetches calibration badges when the date changes. If
`sudo date` fails once (the sudoers drop-in is applied later, or the call times out), the
in-memory offset covers Python but every later sync keeps retrying the OS clock until it
succeeds, so no restart is needed after running `apply-sudoers.sh`. The endpoint is public
but bounded: a LAN browser cannot rewind the clock below the **audit floor** — the newest
transaction stamped at or before the clock as it stands, snapshotted before the last
forward jump (403; after a power-off the Pi clock is behind, so a normal correction runs
forward). Rows stamped *later than the clock* are, by definition, leftovers from an earlier
bad push, so they are never used as the floor; and the snapshot is only dropped by a
*genuine* correction, defined as a sync that lands back at the clock the Pi would show had it
never been jumped (measured from the pre-jump clock plus elapsed monotonic time). That second
half matters: a partial rewind such as 2099 → 2098 is a legal sync with a negative drift, but
the Pi is still decades fast, so the snapshot has to stay armed or a tap stamped in the
leftover window poisons the next floor. Together they make the rule non-ratcheting: one bad
push (a phone set to 2099, or a PC a few minutes fast) is undone by the next truthful
dashboard poll, and the same wrong browser may push and be corrected again and again without
ever pinning the appliance. Real history stays protected, so a rewind below it is still
refused. A refused sync changes nothing and is reported in the browser console and the header
label's tooltip. Cases that still need the Pi itself (SSH `sudo date -s "<...>"`, or `curl` to
`/api/system/time-sync`, which is loopback — the kiosk UI never posts to this endpoint, so SSH
is the real out-of-band path): rows written during a bad window stay in the ledger as
future-dated entries until real time passes them; every browser on the LAN agreeing with the
wrong clock; a service restart while the clock is still ahead (the snapshot lives in memory);
two browsers driving different wrong future clocks; and the post-power-off case below. Two
recovery steps cover the post-power-off window: once a dashboard poll has put the clock back at
real time, `sudo systemctl restart smart-locker` clears the stale chain and restores the live
audit floor (see below), and `sudo date -s "<...>"` still sets the clock directly over SSH.
`fake-hwclock` restores the clock *saved at shutdown*, so a snapshot taken during a normal
post-boot catch-up has a baseline behind real time by the whole power-off duration (a weekend
is about 60 h), which no truthful catch-up can reach. A chain opened within six hours of boot
— the first browser correcting the stale clock — moves that *baseline* forward on any applied
sync within an hour of the clock (ordinary PC or handset skew); the floor itself is untouched.
So the window closes only when a rewind lands at or below the re-anchored baseline, and until
that happens the LAN floor is still the pre-power-off snapshot: a rewind above it (a phone
dated yesterday) is accepted instead of refused. By arrival order, with a 60 h stale boot and a
borrow since boot: a PC two minutes slow re-anchors and stays open, and the backdate's own
rewind then retires the chain (200); forward-only corrections — one fast PC, or a Pi crystal
slower than the PCs — re-anchor on every poll and never retire, and the backdate then lands
below the baseline and retires it (200); truthful polls inside the ±5 s dead band are no-ops
that never re-anchor, and the backdate does not retire the chain either (200); only "a fast PC
and then a truthful PC" retires the chain before the backdate (403). That gap is not one
correction wide: forward-only and dead-band-only polling never close it before a backdate, and
a dead-band-only site keeps it open until a later rewind — the same exposure as before
re-anchoring existed, now stated instead of implied. It
never refuses a truthful browser. The code deliberately does not raise the floor to the newest
row at or before the jumped clock, nor retire on those polls: inside the boot window a `+10 d`
push looks exactly like a catch-up, and one borrow in that window would make the mis-stamped
row the newest row at or before the jumped clock, so raising the floor (or retiring, which
reads the same live floor) would then refuse every truthful correction — the permanent pin. The
same reasoning rules out remembering the pre-rewind clock as the next cutoff, which an earlier
review suggested: a `+10 min` push is inside the plausible band, so the row *it* mis-stamped
would become the next snapshot floor and a legitimate PC five minutes slow would be refused.
A backdate that *is* accepted is **not** transient either. The clock does come back on the next
truthful poll, but that poll is a forward jump, and its snapshot cutoff is the backdated clock,
so every row written since boot is dropped from the floor again and a second backdate is
accepted. The backdate / truthful poll loop repeats, and post-boot rows stay backdatable until
the service restarts **while the clock is back at real time** — a fresh process has no chain, so
the floor is read at the real clock and the next backdate is refused. Past six hours of uptime
that new chain cannot be re-anchored at all, so no arrival order drains it. Closing the window
for good needs a persisted, trustworthy "last known truthful time", which the process does not
keep. A
chain opened later in the run is never re-anchored, and an eligible one is refused when the
clock is more than 30 days past its floor, so a wrong future clock cannot be walked back and
retired while the Pi is still fast. If
`SMART_LOCKER_PUBLIC_URL` and `SMART_LOCKER_DASHBOARD_SHARE_PATH` are set,
startup writes `dashboard.url` on the share so a double-click opens the live page.

**Download Excel:** the admin panel can generate a Devices / Transactions / Users snapshot
in memory for download. It does not write an export workbook to the share.

**Why the import is scheduled, not instant:** the Pi can't reliably get a "file changed"
notification for a file that lives on a network share (the Linux mechanism for this,
*inotify*, doesn't see edits made by other computers on a CIFS/SMB mount). So instead of a
live file-watch, the system imports on startup and every 5 minutes. To pull changes in
immediately, use **Sync source** in the admin panel, or run
`python -m scripts.sync_source`.

---

## 9. Operations — logs, troubleshooting, self-healing & updates

**Logs** are in two places:

```bash
journalctl -u smart-locker -n 100 --no-pager   # the service's output (systemd journal)
tail -f logs/smart_locker.log                  # the app's own rotating log file
```

**The NFC reader isn't detected (`pcsc_scan` shows nothing):**
- Confirm `pcscd` is running: `sudo systemctl status pcscd`.
- Re-seat the USB cable; try a different USB port.
- A kernel NFC module can grab the reader. If so, blacklist it:
  `echo -e "blacklist pn533\nblacklist pn533_usb\nblacklist nfc" | sudo tee /etc/modprobe.d/blacklist-nfc.conf` then reboot.
- The app's error message will tell you the Linux fix: `sudo systemctl start pcscd`.
- If `import smartcard` fails in the venv, confirm `python3-pyscard` is actually installed
  (`dpkg -l python3-pyscard`) and that the venv was created with `--system-site-packages` —
  see Section 3a/4.3.

**`SCardEstablishContext: Access denied (0x8010006A)` (pcscd is running, socket is fine):**
- On Raspberry Pi OS **trixie**, this is a **polkit** denial — not a socket/permission
  problem. Even with a world-writable `/run/pcscd/pcscd.comm` and the user in the `pcscd`
  group, non-console sessions (SSH, systemd services) get denied by default.
- `install.sh` installs the fix automatically at
  `/etc/polkit-1/rules.d/50-smart-locker-pcsc.rules` (grants `access_pcsc` /
  `access_card` to members of `pcscd` or `plugdev`). Re-run
  `sudo bash deploy/install/install.sh` if that file is missing, then
  `sudo systemctl try-restart polkit && sudo systemctl restart pcscd`.
- Confirm: `pcsc_scan` should then list the ACR1252U without the Access denied error.

**`sudo: deploy/install/install.sh: command not found`:**
- The executable (`+x`) bit was stripped when files were copied from Windows via
  exFAT (exFAT has no POSIX permissions). Run
  `sudo bash deploy/install/install.sh` instead — `bash <script>` does not need
  the +x bit. Do **not** use `sudo deploy/install/install.sh` (no `bash`).

**`pip` fails with `No matching distribution found for SQLAlchemy` (or similar) during install:**
- The wheelhouse was built for a different Python ABI (e.g. cp311 wheels on a
  cp313 / trixie Pi). `install.sh` now fails fast with a clear message before pip
  partially installs. Fix: re-run `deploy/install/build-wheelhouse.sh` on a machine
  with internet (it targets Python 3.13 / cp313), recopy `deploy/wheelhouse/` and
  `deploy/system-packages/` onto the Pi, re-run the installer.

**The locker share won't mount:**
- `sudo mount /mnt/locker` prints the error. A "permission denied" usually means the
  credentials file is wrong; a "host is down"/timeout means the network or server path is
  wrong.
- Try a different SMB version in the fstab line: `vers=3.0` → `vers=2.1` → `vers=1.0`.
- Check the server path with another machine first (`\\SERVER\share` in Windows Explorer).

**The kiosk screen doesn't appear after boot:**
- Confirm the desktop auto-login is on (Section 5) and the autostart entry exists:
  `~/.config/autostart/smart-locker-kiosk.desktop`.
- Run the launcher by hand to see errors: `deploy/kiosk/start-kiosk.sh`.
- Confirm the backend is up first: `curl -s -o /dev/null -w '%{http_code}\n' http://localhost:8000/` should print `200`.

**An "Unlock Login Keyring" (or password) dialog covers the kiosk:**
- The keyring is suppressed in three places: `~/.config/autostart/gnome-keyring-{pkcs11,secrets,ssh}.desktop`
  written with `Hidden=true` and `X-GNOME-Autostart-enabled=false`, no
  `~/.local/share/keyrings/*.keyring` file, and `GNOME_KEYRING_CONTROL=""` plus the Chromium
  flags `--password-store=basic --use-mock-keychain --disable-encryption` in `start-kiosk.sh`.
- If the prompt still appears after a reboot, check the daemon is really gone
  (`ps -ef | grep '[g]nome-keyring'`), run `deploy/kiosk/start-kiosk.sh` by hand as the kiosk
  user to re-apply the suppression, or re-run `sudo bash deploy/install/install.sh` (an
  in-place `update.sh` also writes the overrides, best-effort, after a healthy update).

**The backend won't start:** `journalctl -u smart-locker -n 50 --no-pager`. The most common
cause is a missing or malformed `.env` (encryption keys not pasted in).

### Running unattended — what recovers on its own

The Pi lives in the locker, far from you, so it is built to heal itself:

- **Crashes restart automatically.** The systemd service uses `Restart=always` with
  `StartLimitIntervalSec=0`, so if the app ever dies it comes back within a few seconds and keeps
  retrying *forever* — a transient fault clears itself with no one on site. It also starts on boot
  and after a power cut.
- **A down locker share doesn't stop the kiosk.** The share is a *soft* dependency: borrow/return keep
  working from the local database; only import/export pause until the share returns.
- **Sync never crashes the app.** If the Excel file is left open/locked, or the share drops, the
  import/export is logged and skipped — the kiosk stays up and the next scheduled or manual sync
  retries.

### Is it alive? Check from any browser — no SSH, no Linux

- **Health:** open `http://<pi-address>:8000/api/health`. It returns a small JSON you can bookmark:
  `status` (`ok`/`degraded`), `uptime_seconds`, `database`, `nfc_reader`, and the last sync result.
- **Dashboard:** open `http://<pi-address>:8000/dashboard` for Inventory / Locker / Display (all dashboard endpoints public; 5-tap clock opens users/logs/NFC).
- If `/api/health` doesn't load at all, the Pi is off or off the network (power / cable / Wi-Fi) —
  the one situation that needs someone physically there.

### Updating the software (no internet)

On your laptop run `python -m scripts.package_update` (or `python -m scripts.copy_update`)
to build `smart_locker_update.zip`, copy it onto a USB stick or the `/mnt/locker` shared
folder, and tap hidden-admin **Software Update**. Do not copy onto the live
`/home/locker/smart_locker` folder in the file manager. Do not `git reset` on the
appliance — that is not a full update.

**1. On your laptop (Windows / macOS / Linux)**

From your git checkout:

```bash
python -m scripts.package_update
python -m scripts.package_update --dest D:\\
```

Omit `--dest` if you want `smart_locker_update.zip` in the project root (or if exactly one
removable USB drive is plugged in on Windows). That packages `smart_locker/`, `config/`,
`scripts/`, `deploy/`, `requirements.txt`, `.env.example`, and documentation into
`smart_locker_update.zip` (strictly excluding `.env`, `*.db*`, `venv/`, `logs/`, `backups/`,
and `smart_locker/frontend/images/*`, with all `deploy/**/*.sh` scripts normalized to Unix
`LF` line endings).

If `requirements.txt` added new Python packages, pass `--with-deps` after rebuilding the
offline wheelhouse:

```bash
deploy/install/build-wheelhouse.sh
python -m scripts.package_update --with-deps --dest D:\\
```

**2. Apply on the Pi**

Plug the USB stick in (or drop `smart_locker_update.zip` in the `/mnt/locker` shared folder).
Hidden admin (idle clock 5×) → **Software Update**. `update.sh` searches for
`smart_locker_update.zip` (or legacy `locker-updates/`) in order:
1. Mounted USB drives (`/media/*/*`, `/mnt/usb*`)
2. Unmounted USB partitions (`/dev/sd[a-z][0-9]`, mounted read-only)
3. The mounted SMB/CIFS shared folder (`/mnt/locker/smart_locker_update.zip` or the directory containing `SMART_LOCKER_SOURCE_EXCEL_PATH`)
4. Local `$APP_DIR/smart_locker_update.zip`

It then unpacks the archive into a clean staging directory, refuses the package if its
`VERSION` is the same as (`up_to_date`) or older than (`failed`) the running version,
backs up code + DB, syncs updated code into `$APP_DIR`, safely appends any newly
introduced `SMART_LOCKER_*` keys from `.env.example` into `.env` (never overwriting
existing settings), runs `python -m scripts.migrate_db`, restarts `smart-locker.service`,
verifies `/api/health`, and auto-rolls back on failure.

> **Security / Trust Boundary Note (`/mnt/locker` & Excel folder):** `smart_locker_update.zip` is an
> unsigned archive and `update.sh` runs as `root` when an admin triggers **Software Update**
> on the kiosk. Because both `SHARE_DIR` (`/mnt/locker`) and the directory holding
> `SMART_LOCKER_SOURCE_EXCEL_PATH` are searched when no USB update is plugged in, write access
> to **both** directories is inside the appliance trust boundary: anyone who can write to either
> folder can stage a `smart_locker_update.zip` (or `locker-updates/`) that the next USB-less
> **Software Update** applies as root. Restrict write permissions on `/mnt/locker` and the
> `SMART_LOCKER_SOURCE_EXCEL_PATH` folder to trusted accounts/PCs (see ADR 0007).

**First apply of this `update.sh`:** copy only `deploy/install/update.sh` onto the Pi
(keep LF — do not open it in Notepad), then SSH:

`sudo bash /home/locker/smart_locker/deploy/install/update.sh`

(or tap **Software Update** after that copy). Later applies use the button, or the same
SSH command. If the app is not running, the button is unavailable — use SSH. The button
relies on the sudoers drop-in that `apply-sudoers.sh` writes to `/etc/sudoers.d/smart-locker`.

**First apply of Stop system / Shut down:** the *old* `update.sh` on the Pi does not
refresh sudoers. After this release is on disk, SSH once:

`sudo bash /home/locker/smart_locker/deploy/install/apply-sudoers.sh`

Without that, **Stop system** and **Shut down** return an error (sudoers still has
only the update rule). Later `update.sh` applies refresh sudoers themselves.

The backend restarts for a few seconds. The kiosk stays on the updating overlay,
then reloads. Progress (including the discovered `source` path) is in `logs/update.log`
and `logs/update-status.json`.

An older archive or tree than the Pi `VERSION` file is refused before the service is stopped.
The same version is treated as already up to date (`up_to_date`).

**Leave these on the Pi forever (never copy them from a Windows tree)**

- `.env`
- `smart_locker.db` (plus `-wal` / `-shm`, `last_sync.json`, and `pending_cleared_pms.json`)
- `venv/`
- `deploy/wheelhouse/` (preserved on the Pi; pass `--with-deps` to `package_update` when shipping new or updated wheels)
- `deploy/system-packages/`
- `logs/`
- `backups/`
- `.git/`
- device photos and static UI images under `smart_locker/frontend/images/` (excluded from `smart_locker_update.zip` and preserved across updates so local device photos are never overwritten)

---

## 10. Tests

The test suite needs no NFC hardware (it uses in-memory SQLite and mock data):

```bash
python -m pytest tests/ -v                      # all tests
python -m pytest tests/api -v                   # API end-to-end tests only
python -m pytest tests/test_architecture.py -v  # modular architecture & boundary checks
```

---

## 11. Configuration reference

All settings live in `.env` (loaded by `config/settings.py`). The Pi template
`deploy/.env.pi.example` pre-fills sensible values.

| Variable | Default | Description |
|---|---|---|
| `SMART_LOCKER_ENC_KEY` | (required) | AES-256-GCM key, base64 — from `generate_key` |
| `SMART_LOCKER_HMAC_KEY` | (required) | HMAC-SHA256 key, base64 — from `generate_key` |
| `SMART_LOCKER_DB_PATH` | `smart_locker.db` | SQLite path — keep on the Pi's local disk |
| `SMART_LOCKER_READER_NAME` | `ACR1252` | Substring filter for the NFC reader name |
| `SMART_LOCKER_SESSION_TIMEOUT` | `120` | Idle session timeout (seconds) |
| `SMART_LOCKER_MAX_BORROWS` | `15` | Max devices a user can hold at once (existing installs: change `SMART_LOCKER_MAX_BORROWS=5` to `15` in `.env` after `update.sh`, then restart `smart-locker`) |
| `SMART_LOCKER_API_HOST` | `0.0.0.0` | Web server bind address |
| `SMART_LOCKER_API_PORT` | `8000` | Web server port |
| `SMART_LOCKER_SOURCE_EXCEL_PATH` | (empty) | Device master list on the share to import; empty disables auto-import |
| `SMART_LOCKER_SOURCE_SYNC_INTERVAL_MINUTES` | `5` | Minutes between automatic source imports (startup + admin Sync still run); CIFS paths are polled |
| `SMART_LOCKER_LAST_SYNC_PATH` | `last_sync.json` next to the DB | Admin last-sync snapshot; keep on the Pi's local disk |
| `SMART_LOCKER_PUBLIC_URL` | (empty) | Origin of this Pi as other PCs see it (e.g. `http://192.168.1.10:8000`); with the share path, startup writes a dashboard launcher |
| `SMART_LOCKER_DASHBOARD_SHARE_PATH` | (empty) | Folder (or `.html` path) on the locker share for `dashboard.url`; empty skips the launcher |
| `SMART_LOCKER_PHOTO_INPUT_PATH` | (empty) | Folder watched for device photos; empty disables |
| `SMART_LOCKER_KEEP_BACKUPS` | `5` | How many old code+DB backup pairs `update.sh` keeps under `./backups` before pruning |
| `SMART_LOCKER_MAX_LOCKER_SLOT` | `500` | Highest selectable locker slot number |
| `SMART_LOCKER_CALIBRATION_WARN_DAYS` | `14` | Days before `calibration_due` that shows `due_soon` |
| `SMART_LOCKER_ASSET_LABEL` | `PM` | Display label for the asset identifier (e.g. `PM`) |

---

## 12. What's built vs. what's next

**Built:** NFC enrollment & authentication (AES-256-GCM + HMAC), single-user sessions with
timeout, device tracking with the full schema, NFC **device tags** (same ACR1252U; auto
borrow/return after login), borrow/return with admin overrides and per-user limits,
self-service registration, Excel catalog refresh (no locker insert), Location
write-back into `device-list.xlsx`, on-demand Excel download, photo assignment, the
`/dashboard` (Inventory / Locker / Display; public catalog GET; owner/bind/unbind, user rename, and users/tx/owners are all public; share launcher), the FastAPI REST API + SSE bridge, the
6-screen kiosk UI, **Raspberry Pi appliance deployment** (systemd service, CIFS mount,
Chromium kiosk, fully offline install including the no-PyPI-wheel `pyscard` case), and a
hardware-free pytest suite.

**Next:** calibration-due notifications, a full admin web panel, MIFARE sector reading, and
multi-reader support.

---

## 13. Understanding the frontend files

The frontend is three files, each with one job. A common beginner confusion: **JavaScript is
not Java** — they are different languages that happen to share part of a name. JavaScript
runs inside the browser and controls what the page does.

Think of building a house:

```
index.html  →  The structure   (walls, rooms, doors — what exists)
style.css   →  The appearance  (paint, furniture, lighting — what it looks like)
app.js      →  The behaviour   (electricity, plumbing — what it does)
```

None of these files is useful on its own. They only work as a set.

### index.html — structure

HTML is the skeleton of the page: a list of **elements** (tags) describing what content
exists. Every tag has an opening and a closing form:

```html
<div class="auth-card">           <!-- open a box, give it a name ("auth-card") -->
  <div class="auth-title">        <!-- a smaller box inside it -->
    Card Not Recognized           <!-- the visible text -->
  </div>
</div>
```

The `class="..."` attribute is just a label — it does nothing by itself; it's how
`style.css` and `app.js` find that element. The `id="..."` attribute is similar but must be
**unique** (one element per page). Each screen is a `<div class="screen">`; only one is
visible at a time, and JavaScript decides which:

| Element id | What it is |
|---|---|
| `screen-idle` | "Tap your card" screen |
| `screen-register` | Self-service registration |
| `screen-auth-failed` | Red error screen |
| `screen-main-menu` | Welcome + tap-the-device + Locker / Return |
| `screen-borrow` | Locker availability overlay (in / out) |
| `screen-return` | Device grid for returning |
| `overlay-device-detail` | Device detail popup |
| `overlay-inactivity` | Countdown warning |
| `overlay-slot` | After borrow/return: take from / put in slot N |
| `overlay-admin` | Hidden admin panel (5× clock tap) |

### style.css — appearance

CSS is a list of rules: *"find elements that match this selector, apply these visual
properties."* A **dot** (`.auth-title`) matches a class; a **hash** (`#clock-time`) matches
an id. **CSS variables** at the top let you change the whole look in one line:

```css
:root {
  --accent: #009641;   /* kiosk green — change once, the whole UI follows */
  --danger: #ef4444;
}
color: var(--accent);
```

Screen transitions use a `clip-path` trick: every screen starts clipped (hidden); when
JavaScript adds the `active` class, CSS animates it into view (a bottom-to-top wipe).
JavaScript triggers it; CSS does the animation.

### app.js — behaviour

JavaScript reacts to events (clicks, timers, server replies) and can read/modify the HTML
and CSS live. It finds elements (`document.getElementById(...)`), changes them
(`element.classList.add('active')`), and talks to the server without freezing the page using
`async`/`await`:

```js
async function apiGetDevices() {
  const res = await fetch('/api/devices');   // ask the backend
  return res.json();                          // turn the reply into JS data
}
```

The state object `S` is the app's memory — `{ screen, user, devices, selected, mode }`. Every
important decision reads or writes it.

### How they connect

```
User taps "LOCKER"
  → app.js listener → openBorrow()
      → navigate('borrow')   JS adds .active to #screen-borrow → CSS wipes it in
      → apiGetDevices()      JS fetches /api/devices → builds the in/out card grid
```

### Where to look to change something

| You want to... | File | Search for... |
|---|---|---|
| Change a colour | `style.css` | `:root {` at the top |
| Change the font | `style.css` | `--font-display` / `--font-body` |
| Change a button label | `index.html` | the button's text |
| Change the locker in/out badge | `app.js` | `borrow-badge` |
| Change the inactivity timeout (UI) | `app.js` | `cdSeconds` in the `S` object |

---

## 14. The REST API

The backend API lives in `smart_locker/api/` (`routes.py` aggregates the domain routers
`kiosk_routes.py`, `admin_routes.py`, `dashboard_routes.py`, and `system_routes.py`, with
shared request models in `schemas.py` and dependencies in `deps.py`), alongside a
Server-Sent Events (SSE) stream (`sse.py`) that bridges card taps to the browser.

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/session` | Current session state (kiosk loopback; LAN 403) |
| `POST` | `/api/session/end` | End the session |
| `POST` | `/api/session/touch` | Reset the inactivity timer |
| `GET` | `/api/devices` | All devices with status, borrower, metadata |
| `POST` | `/api/devices/{id}/borrow` | Borrow a device |
| `POST` | `/api/devices/{id}/return` | Return a device (admins on behalf) |
| `POST` | `/api/register` | Start self-registration (validates the name; kiosk loopback) |
| `POST` | `/api/register/cancel` | Cancel a pending self-registration (kiosk loopback) |
| `GET` | `/api/registrants` | Approved names for self-registration |
| `POST` | `/api/admin/session` | Start the hidden admin-panel session |
| `POST` | `/api/admin/register` | Admin manual enrolment (skips name check) |
| `POST` | `/api/admin/devices/{id}/owner` | Assign or clear the borrower of a locker device (SQLite-first, mirrors Excel Location) |
| `POST` | `/api/admin/devices/{id}/bind-tag` | 60s window to bind the next sticker to that device |
| `POST` | `/api/admin/devices/{id}/unbind-tag` | Clear the sticker HMAC on that device |
| `DELETE` | `/api/admin/devices/{id}` | Permanently delete a locker device from SQLite (also `POST /api/admin/devices/{id}/delete`; snapshots transaction history, frees slot/tag, updates Excel Location) |
| `POST` | `/api/admin/sync-source` | Trigger the source Excel import now |
| `GET` | `/api/admin/export-excel` | Download the full database as `.xlsx` |
| `GET` | `/api/dashboard/devices` | Public locker inventory (SQLite, no auth) |
| `GET` | `/api/dashboard/inventory` | Public company catalog (live Excel + SQLite locker overlay, no auth) |
| `GET` | `/api/dashboard/display` | Public kiosk screen snapshot (no person names; no auth) |
| `GET` | `/api/dashboard/owners` | Owner dropdown names (active users + registrants + in-locker token); public |
| `POST` | `/api/dashboard/owner` | Change owner/borrower of a locker PM (SQLite-first + Excel mirror) or non-locker PM (Excel); public |
| `POST` | `/api/dashboard/devices/{device_id}/slot` | Move a locker device to slot 1..MAX_LOCKER_SLOT (shared slots allowed; public) |
| `POST` | `/api/dashboard/slot` | Move a locker device by PM to slot 1..MAX_LOCKER_SLOT (shared slots allowed; public) |
| `DELETE` | `/api/dashboard/devices/{device_id}` | Permanently delete a locker device from SQLite (also `POST /api/dashboard/devices/{device_id}/delete`; public; snapshots transaction history, frees slot/tag, updates Excel Location) |
| `POST` | `/api/dashboard/bind-tag` | Arm 60s NFC bind for a locker PM (public; tap at the reader) |
| `POST` | `/api/dashboard/unbind-tag` | Clear sticker HMAC on a locker PM (public) |
| `POST` | `/api/kiosk/display` | Kiosk heartbeat of the current screen |
| `GET` | `/api/dashboard/transactions` | Transaction history (public) — `?limit=` 1..1000, default 500; rows carry `pm_number` (falls back to the deleted-device snapshot) |
| `GET` | `/api/dashboard/users` | Registered-users list (public) |
| `POST` | `/api/dashboard/users/{user_id}/name` | Rename a user (public; trims 1..100 chars, duplicate names 409, Excel Location updates on write-back) |
| `POST` | `/api/dashboard/users/{user_id}/role` | Set a user's role to `admin`/`user` (public; demoting the last active admin is 409) |
| `POST` | `/api/dashboard/users/{user_id}/remove` | Soft-deactivate a user row (public; 409 on last active admin or outstanding borrowed devices) |
| `POST` | `/api/dashboard/users/{user_id}/reactivate` | Reactivate a soft-deactivated user (public; 409 when an active user holds the same name) |
| `DELETE` | `/api/dashboard/users/{user_id}` | Permanently delete a user row (also `POST /api/dashboard/users/{user_id}/delete`; public). Merges loans and transaction history into `reassign_to_user_id` or an active duplicate name, else returns borrowed devices to the locker and snapshots the name on transaction logs |
| `POST` | `/api/system/time-sync` | Synchronize the offline Pi clock from a dashboard browser timestamp (`epoch_ms` within `2025-01-01..2100-01-01`; public). A non-loopback caller cannot rewind below the audit floor (newest transaction stamped at or before the clock, snapshotted before the last forward jump and retired only by a genuine correction landing at or below the chain baseline; a post-power-off chain's baseline moves on a one-hour-or-less correction but the floor does not; 403) |
| `GET` | `/api/events` | SSE stream — card-tap, auth, and session events (kiosk loopback only) |

`GET /api/devices` returns per device: `id`, `pm_number`, `name`, `device_type`,
`serial_number`, `manufacturer`, `model`, `locker_slot`, `description`,
`image_path`, `calibration_due`, `calibration_state` (`ok` | `due_soon` | `due` |
`overdue` | null), `calibration_days_left`, `calibration_warning`, `status`, `borrower_name`, `has_tag`
(bool — no HMAC digest). Device-tag HMAC is never on this payload, the public
dashboard, or Excel export (export uses Tagged Yes/No). `GET /api/dashboard/devices`
and `GET /api/dashboard/inventory` carry the same calibration fields.

**Calibration warning:** before the due date the unit shows a due-soon badge and
borrows normally (`SMART_LOCKER_CALIBRATION_WARN_DAYS`, default 14, sets the window).
On the due date and after, borrow and transfer remain allowed with a prominent
`calibration_warning` in the UI, API/SSE payloads, and `TransactionLog.notes`;
return always works.

**The NFC → browser bridge:** the background NFC listener detects a tap and puts an event on
a queue; `GET /api/events` streams it to the kiosk browser (loopback only), which then runs
the auth/registration flow. FastAPI serves the kiosk UI (`index.html`) and the dashboard as
static files from `smart_locker/api/server.py`.

---

## 15. NFC device tags

Each locker device can have a cheap NFC sticker (NTAG213/215, same ACR1252U as work cards).
The sticker UID is stored only as `devices.tag_hmac` (HMAC-SHA256, same key as work cards).
The raw UID is never stored or logged. `devices.barcode` is an unused leftover column
(not imported, not exported, not on the API).

**Flow:** tap work card → tap the sticker (or pick on screen). Auto-intent is a two-step
Return → Borrow flow: available → borrow (with a calibration warning when due today or
overdue); borrowed by **anyone** → the first tap returns it — the original borrower is
credited on the transaction log and `performed_by` records the tapping user — and the very
next tap (theirs or anyone else's) borrows it under the logged-in user; maintenance → fail.
There is no one-step handover prompt. The session stays open. A **work-card** tap
still logs out; a device tag does not. An unknown UID while logged in stays logged in.

**Register Device** (hidden admin panel): pick the unit (or enter **PM**), pick a **slot** — an occupied one is fine — tap the
sticker. Catalog (name, type, manufacturer, model, serial, cal) is copied from Excel.
Unknown PM or share down fails with no ghost row. Existing rows can bind / unbind /
change slot. The list shows **name + PM**. CLI bind-only:
`python -m scripts.enroll_device_tag --pm PM-001` (or `--uid HEX`, `--force` to replace).
There is no USB barcode scanner and no `GET /api/devices/barcode/{barcode}`.

---

## 16. Future improvements

- **Calibration-due notifications** — dates warn on borrow/transfer and badge the kiosk card and dashboard cells; a proactive reminder system is not.
- **Full admin web panel** — edit users/devices from the browser (today: dashboard owner edit + the 5-tap overlay for users/logs/NFC, + the kiosk's hidden admin panel).
- **MIFARE sector reading** — APDU commands exist in `nfc/apdu.py` but aren't wired in.
- **Multi-reader support** — currently the first matching reader is used.
- **Email / webhook alerts** — overdue devices, borrow-limit hits.
- **Device condition reporting** — let users flag damaged equipment on return.
