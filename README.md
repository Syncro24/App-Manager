# ark

A Windows-style "Apps & features" manager for Arch-based Linux. See what's installed and remove what you don't need, find and install new apps with clear trust labels, install things you downloaded in a browser, and keep an eye on your drives, all from one window.

It's a single-file Python/Tk program with no third-party dependencies. It installs into `~/.local`, so it never touches system files or your desktop shell's files.

![ark, Storage tab](docs/screenshots/storage.png)

*The Storage tab: reclaimable space, drive health and partition usage.*

> **Status: beta (0.13.x).** Developed on CachyOS (Arch-based, btrfs, NVMe, a Wayland compositor). Other Arch derivatives should work but are untested. The parsing and command-building logic has automated tests that run on fake data; the window itself has only been checked by hand on the author's machine. Bug reports are very welcome (see below).

## Features

### Installed
- Lists your apps: pacman packages that have a launcher entry, Flatpaks, and AppImages installed through ark. Switch to **All packages** to see libraries too.
- **Category chips** (Internet, Media, Games, Graphics, Office, Development, Education & Science, System & Utilities, Other) with a count on each, taken from the app's own launcher info.
- Search, sort by any column, multi-select, details pane (description, size, install date, what depends on it).
- **Launch** starts the selected app (also Enter on the list), which is handy right after installing something.
- **Uninstall** shows a preview first, including the unneeded dependencies that will go with it, and warns if another app uses one of them optionally. Packages are removed with `pacman -Rns`, so leftover config files go too.
- Flatpak extras: optionally delete the app's data and remove unused runtimes. Uninstalling an AppImage deletes the file and its launcher entry.
- Core system and desktop packages are protected and can't be removed from here.

### Get apps
- **App icons** in the Installed, category and search lists, taken from the AppStream catalogs and your icon theme.
- **App page:** double-click a result for its description and screenshots. Screenshots are downloaded from the address in the catalog when you open the page.
- **Updates:** the landing page lists updates for your installed apps, or says up to date. Flatpak apps can be updated one at a time. Repo apps are updated together with **Update system**, because Arch doesn't support partial upgrades. AUR packages aren't checked.
- **Browse by category:** before you search, eight category cards open a list of every app in that category from A to Z, with a filter box. The list comes from the AppStream catalogs of your repos and Flathub. Apps your enabled repos don't have are left out.
- Search official repos, Flathub and (optionally) the AUR in one place.
- Every result shows where it comes from and how much to trust it:

  | Source | Label | Trust info |
  | --- | --- | --- |
  | Official Arch repo | Official · extra | Official Arch repo |
  | Distro repo (CachyOS, EndeavourOS, Garuda) | Distro · name | Distro repo |
  | Other repo | Repo · name | Third-party repo |
  | Flathub | Flathub | Sandboxed |
  | AUR | AUR | votes, last updated, out of date / orphaned |

- Exact name matches come first; official repos rank above Flathub, and Flathub above the AUR. Already installed items show **Installed ✓**.
- **Install…** shows a preview: dependencies and download size for repo packages, the source for Flatpaks.
- **The AUR is off by default.** AUR packages are community-made scripts built on your PC. The Install button stays disabled until you've looked at **View PKGBUILD** and ticked "I looked at the script and I trust this package". Installs go through `paru` or `yay`, running inside ark (it skips their built-in PKGBUILD pager, since you already reviewed the script here, but still asks you before installing).

### From file
Install things you downloaded in a browser, with a safety check first. The tab lists installable files in your Downloads folder (or use **Choose a file…**), and you can also start it with `ark-manager /path/to/file`.

| File | What happens |
| --- | --- |
| `.AppImage` | Moved to `~/Applications`, made runnable, given a launcher entry, and listed in **Installed** so it can be uninstalled. Nothing is run during install. |
| `.pkg.tar.zst` (and `.xz`) | Shows the package details first (version, size, packager, whether it has an install script, whether a `.sig` file is next to it), then installs with `pacman -U`. |
| `.flatpakref` / `.flatpak` | Installed with Flatpak for your user (no password needed). |
| `.deb` / `.rpm` | Never installed directly, because converting them often breaks things. **Find a safer version** searches the repos and Flathub for the same app. |
| `.exe` / `.msi` | Explained as Windows programs (they need Wine or Bottles); not installed. |

For every file you also see its SHA-256 (to compare with the one on the download page) and, if your browser recorded it, the URL it came from. You must tick "I trust where this file came from" before anything installs.

AppImages aren't sandboxed, and many need `fuse2` to start (`sudo pacman -S fuse2`). ark doesn't import an AppImage's own icon or menu info; the launcher entry uses a generic icon.

### Storage
- **Reclaimable space:** package cache (keeps the 2 newest versions of each), unused packages, system logs (trimmed to 200 MiB), Trash, unused Flatpak runtimes, and `~/.cache`. Each row has its own button. **Clean safe items** runs only the safe ones (package cache, logs, Trash, Flatpak runtimes); unused packages and `~/.cache` always need a review step.
- **Drives:** every disk with a color-coded partition layout and a usage bar per mounted partition in the matching color. Internal disks have a **Check health** button (SMART: healthy/warning/failing, temperature, wear, power-on hours).
- **USB drives:** one compact card with **Eject**. Open the partition list for Open, Mount and Unmount.
- **Open in Partition Manager** hands off to GNOME Disks, KDE Partition Manager or GParted for repartitioning and formatting. ark deliberately doesn't format or repartition disks itself.
- Mounting, unmounting and ejecting only work on removable drives, and system mounts (`/`, `/boot`, `/home`, …) are refused.
- A small disk-usage bar for your main disk is always visible at the bottom of the sidebar.

## Requirements

Required:
- Python 3.10+ and Tk: `sudo pacman -S tk`
- `pacman` and/or `flatpak`

Optional (the app tells you when one is missing):

| Package | Needed for |
| --- | --- |
| `paru` or `yay` | Installing from the AUR |
| `archlinux-appstream-data` | Listing all repo apps in the categories |
| `libjxl` | Showing repo app icons in the catalog |
| `librsvg` | Showing SVG app icons |
| `smartmontools` | Drive health checks |
| `udisks2` | Mount, unmount, eject |
| `pacman-contrib` | Update checks (`checkupdates`) and package cache cleanup (`paccache`) |
| `fuse2` | Running AppImages |
| `gnome-disk-utility` or `partitionmanager` | The Partition Manager button |
| A polkit agent | Any task that needs administrator rights |

## Install, update and uninstall

Install and update must be run **from inside the project folder**, the one that contains `ark.py`. Run anywhere else, `python3 ark.py` fails with `No such file or directory`.

### Install

With git:

```bash
git clone https://github.com/Syncro24/Ark.git
cd Ark                      # go into the folder that was just created
python3 ark.py --install
```

Without git: on the GitHub page choose **Code → Download ZIP**, then:

```bash
cd ~/Downloads              # or wherever you saved the ZIP
unzip Ark-main.zip
cd Ark-main                 # the ZIP's folder is named Ark-main, not Ark
python3 ark.py --install
```

This puts the program in `~/.local/share/ark-manager/`, a command in `~/.local/bin/ark-manager`, and a launcher entry in `~/.local/share/applications/`. Open it from your app launcher (search "ark") or run `ark-manager`.

### Update

For a git clone (change `~/Ark` if you cloned it somewhere else):

```bash
cd ~/Ark
git pull
python3 ark.py --install
```

For a ZIP, download it again and repeat the ZIP steps. Your settings are kept.

### Uninstall

This works from any folder, even if you deleted the downloaded one:

```bash
~/.local/bin/ark-manager --uninstall
```

It removes the program, command and launcher entry. Settings in `~/.config/ark-manager/` are kept. To remove those too:

```bash
rm -rf ~/.config/ark-manager
```

To check the installed version: `~/.local/bin/ark-manager --version`

Packagers: an Arch `PKGBUILD` is in `packaging/arch/`. It needs a tagged release before it can go on the AUR.

## Keyboard shortcuts

| Key | Action |
| --- | --- |
| Ctrl+1 / 2 / 3 / 4 | Installed / Get apps / From file / Storage |
| Ctrl+F | Jump to the search box |
| Enter (in search) | Search for new apps |
| Enter (on a result) | Install… |
| Enter (on the app list) | Launch |
| Delete (on the app list) | Uninstall… |
| Esc (in search) | Clear the search |
| F5 | Reload the installed list |
| Ctrl+Q | Quit |

## How admin rights work

Removing and installing packages needs root. Your system's password popup (polkit) asks for it; ark never takes your password itself. AUR builds may show the popup more than once.

### If the password popup doesn't appear

1. Run `pkexec true` in a terminal inside your desktop. If a password window appears, the popup works.
2. If it doesn't, no polkit agent is running. On Hyprland: `sudo pacman -S hyprpolkitagent`, then `systemctl --user start hyprpolkitagent`.
3. Add that start command to your compositor's autostart so it runs at every login.
4. On other desktops, use your desktop's agent or `polkit-gnome`. Run only one agent.

### Live progress
Installs and uninstalls show a panel at the bottom of the window with an overall progress bar and each package’s progress. Installs also show speed and time left. Under **Show details** is the program's full output, and an input line for questions it might ask (yes/no). **Cancel** sends Ctrl+C to the running program.

Progress is read from pacman's and Flatpak's own output. If a future version changes its format, the bars may stop moving, but the details view and the install itself keep working.

## Protected packages

These can't be removed from the app: `base`, `pacman`, `glibc`, `systemd`, `bash`, `coreutils`, `sudo`, `polkit`, `quickshell`, `hyprland`, `niri`, `sway`, `mangowc`, `mango`, `sddm`, `greetd`, `python`, `tk`, `networkmanager`, `pipewire`, `wireplumber`, `mesa`, `xorg-xwayland`, `flatpak`, `linux` and anything starting with `linux-`. The check also covers dependencies that would be removed along with your selection. Use a terminal if you really mean it.

To protect more packages (for example your desktop shell), add patterns to `~/.config/ark-manager/config.json`:

```json
{ "protected_extra": ["my-shell*", "my-launcher"] }
```

## Files

| Path | What it is |
| --- | --- |
| `~/.local/share/ark-manager/ark.py` | The installed program |
| `~/.local/bin/ark-manager` | Command wrapper |
| `~/.local/share/applications/ark-manager.desktop` | Launcher entry |
| `~/.config/ark-manager/config.json` | Settings (`include_aur`, `protected_extra`, `hide_flatpak_banner`) |
| `~/Applications/` | AppImages installed through ark |
| `~/.local/share/applications/appimage-*.desktop` | Launcher entries for those AppImages |

## Troubleshooting

- **Search or another screen seems stuck**: check `~/.cache/ark-manager/error.log`, or run `ark-manager` from a terminal, and include the output in a bug report.
- **"Tkinter is missing"**: `sudo pacman -S tk`
- **The password popup never appears**: see "If the password popup doesn't appear" above.
- **Install fails with 404 errors**: your package list is out of date. Run `sudo pacman -Syu`, then try again.
- **"No AUR helper found"**: install `paru` or `yay`.
- **Health check says no SMART data**: reading SMART needs root (use the popup or `sudo smartctl -a /dev/nvme0n1`), and many USB sticks don't support it.
- **Package cache row says "needs pacman-contrib"**: `sudo pacman -S pacman-contrib`
- **An AppImage won't start**: install `fuse2` (`sudo pacman -S fuse2`).
- **A Flatpak app is installed but missing from my launcher**: Flatpak puts launcher entries in its own folders (`~/.local/share/flatpak/exports/share` and `/var/lib/flatpak/exports/share`). Your session only knows about them if they're in `XDG_DATA_DIRS`, and that is set when you log in. If Flatpak was installed or set up after you logged in, log out and back in once. Check with `echo $XDG_DATA_DIRS | tr ':' '\n' | grep flatpak`. ark shows a yellow notice when it detects this, and **Launch** works in the meantime.
- **Disk numbers look slightly off on btrfs**: that's how btrfs reports usage; the app marks those figures as approximate.
- **No icon in the launcher**: the entry uses the `system-software-install` icon from your icon theme; some themes don't include it.

## Limits

- Supports pacman and Flatpak only (Arch, CachyOS, EndeavourOS and similar). Other package managers aren't handled.
- It doesn't format or repartition disks, edit `fstab`, or manage network drives.
- AppImages don't get their own icon or menu entries, and ark only tracks AppImages it installed itself.
- Source archives (`.tar.gz`, `.zip`) and `.sh` installers are not handled.
- Flatpak runtime cleanup can't show its size before running.

## Disclaimer

ark removes packages, deletes files and runs administrator commands on your system. It shows a preview and asks for confirmation first, and it refuses to remove core system packages, but those safeguards aren't a guarantee. Back up anything you can't afford to lose. As the license says, the software is provided as is, without warranty, and the author isn't liable for any loss or damage from using it (see sections 15 and 16 of the [LICENSE](LICENSE)).

## Reporting bugs

Open an issue and fill in the template: it asks for your distro, desktop, version and the terminal output of running `ark-manager`. A screenshot helps for visual problems.

## Development

```bash
pip install pytest pyflakes
python -m pyflakes ark.py tests
python -m pytest
```

The tests use canned output instead of real `pacman`, `flatpak` or disks, and a fake Tk, so they run anywhere without a display. CI runs them on every push.

Contributions are welcome and are licensed under the same terms as the project (GPL-3.0-or-later). If you add a feature, please add a test that covers the command it builds, and keep anything that deletes data behind a preview and a confirmation.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE). Copyright (C) 2026 ran.

In plain words: you're free to use, study, change and share ark. If you share it (modified or not, free or paid), you must keep the copyright notice and give the people you share it with the full source under the same license.