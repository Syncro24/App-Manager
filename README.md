# App Manager

A small Windows-style "Apps & features" manager for Arch-based Linux desktops (written for Serpantinum, works on any desktop). See what's installed, remove what you don't need, find and install new apps safely, and keep an eye on your drives, all from one window.

It's a standalone Python/Tk program. It installs into `~/.local` and never touches your desktop shell's files, so shell updates and reinstalls can't remove it.

## Features

### Installed
- Lists your apps: pacman packages that have a launcher entry, plus Flatpaks. Switch to **All packages** to see libraries too.
- AppImages you installed through App Manager show up here too.
- Search, sort by any column, multi-select, details pane (description, size, install date, what depends on it).
- **Uninstall** shows a preview first, including the unneeded dependencies that will go with it. Packages are removed with `pacman -Rns`, so leftover config files go too.
- Flatpak extras: optionally delete the app's data and remove unused runtimes.
- Uninstalling an AppImage deletes the file and its launcher entry.
- Core system and desktop packages are protected and can't be removed from here.

### Get apps
- Search official repos, Flathub and (optionally) the AUR in one place.
- Every result shows where it comes from and how much to trust it:

  | Source | Label | Trust info |
  | --- | --- | --- |
  | Official Arch repo | Official · extra | Official Arch repo |
  | Distro repo (CachyOS, EndeavourOS, Garuda) | Distro · name | Distro repo |
  | Other repo | Repo · name | Third-party repo |
  | Flathub | Flathub | Sandboxed |
  | AUR | AUR | votes, last updated, out of date / orphaned |

- Exact name matches come first; official repos rank above Flathub, and Flathub above the AUR.
- Already installed items show **Installed ✓**.
- **Install…** shows a preview: dependencies and download size for repo packages, the source for Flatpaks.
- **AUR is off by default.** AUR packages are community-made scripts built on your PC. The Install button stays disabled until you've tapped **View PKGBUILD** and ticked "I looked at the script and I trust this package". Installs go through `paru` or `yay` in a terminal.

### From file
Install things you downloaded in a browser, with a safety check first. The tab lists installable files in your Downloads folder (or use **Choose a file…**), and you can also start it with `app-manager /path/to/file`.

| File | What happens |
| --- | --- |
| `.AppImage` | Moved to `~/Applications`, made runnable, given a launcher entry, and listed in **Installed** so it can be uninstalled. Nothing is run during install. |
| `.pkg.tar.zst` (and `.xz`) | Shows the package details first (version, size, packager, whether it has an install script, whether a `.sig` file is next to it), then installs with `pacman -U`. |
| `.flatpakref` / `.flatpak` | Installed with Flatpak for your user (no password needed). |
| `.deb` / `.rpm` | Never installed directly, because converting them often breaks things. **Find a safer version** searches the repos and Flathub for the same app. |
| `.exe` / `.msi` | Explained as Windows programs (they need Wine or Bottles); not installed. |

For every file you also see its SHA-256 (to compare with the one on the download page) and, if your browser recorded it, the URL it came from. You must tick "I trust where this file came from" before anything installs.

AppImages aren't sandboxed, and many need `fuse2` to start (`sudo pacman -S fuse2`). App Manager doesn't import an AppImage's own icon or menu info; the launcher entry uses a generic icon.

### Storage
- **Reclaimable space:** package cache (keeps the 2 newest versions of each), unused packages, system logs (trimmed to 200 MiB), Trash, unused Flatpak runtimes, and `~/.cache`. Each row has its own button. **Clean safe items** runs only the safe ones (package cache, logs, Trash, Flatpak runtimes); unused packages and `~/.cache` always need a review step.
- **Drives:** every disk with a partition bar and used/total space. Internal disks have a **Check health** button (SMART: healthy/warning/failing, temperature, wear, power-on hours).
- **USB drives:** one compact card with **Eject**. Open the partition list for Open, Mount and Unmount.
- **Open in Partition Manager** hands off to GNOME Disks, KDE Partition Manager or GParted for repartitioning and formatting. App Manager deliberately doesn't format or repartition disks itself.
- Mounting, unmounting and ejecting only work on removable drives, and system mounts (`/`, `/boot`, `/home`, …) are refused.
- A small disk-usage bar for your main disk is always visible at the bottom of the sidebar.

## Requirements

Required:
- Python 3 and Tk: `sudo pacman -S tk`
- `pacman` and/or `flatpak`

Optional (the app tells you when one is missing):

| Package | Needed for |
| --- | --- |
| `paru` or `yay` | Installing from the AUR |
| `smartmontools` | Drive health checks |
| `udisks2` | Mount, unmount, eject |
| `pacman-contrib` | Package cache cleanup (`paccache`) |
| `gnome-disk-utility` or `partitionmanager` | The Partition Manager button |
| A polkit agent | The password popup (otherwise a terminal opens) |

## Install

```bash
python3 app-manager.py --install
```

This puts the program in `~/.local/share/app-manager/`, a command in `~/.local/bin/app-manager`, and a launcher entry in `~/.local/share/applications/`. Open it from your app launcher (search "App Manager") or run `app-manager`.

To update, run `--install` again with the new file. Your settings are kept.

```bash
python3 app-manager.py --uninstall   # removes the program, launcher and command
python3 app-manager.py --version
```

Settings in `~/.config/app-manager/` are left alone on uninstall.

## Keyboard shortcuts

| Key | Action |
| --- | --- |
| Ctrl+1 / 2 / 3 / 4 | Installed / Get apps / From file / Storage |
| Ctrl+F | Jump to the search box |
| Enter (in search) | Search for new apps |
| Enter (on a result) | Install… |
| Delete (on the app list) | Uninstall… |
| Esc (in search) | Clear the search |
| F5 | Reload the installed list |
| Ctrl+Q | Quit |

## How admin rights work

Removing and installing packages needs root. In the confirm dialog you choose how:

- **Password popup** (`pkexec`): needs a polkit agent running.
- **Terminal with `sudo`**: used when the popup is unticked. The app finds your terminal from `$TERMINAL`, then kitty, foot, alacritty, wezterm, konsole, gnome-terminal, xfce4-terminal, xterm.

Your choice is remembered. AUR builds always run in a terminal, because they need prompts.

## Protected packages

These can't be removed from the app: `base`, `pacman`, `glibc`, `systemd`, `bash`, `coreutils`, `sudo`, `polkit`, `quickshell`, `hyprland`, `niri`, `sway`, `mangowc`, `mango`, `sddm`, `greetd`, `python`, `tk`, `networkmanager`, `pipewire`, `wireplumber`, `mesa`, `xorg-xwayland`, `flatpak`, `linux`, anything starting with `linux-` or `serpantinum`. The check also covers dependencies that would be removed along with your selection. Use a terminal if you really mean it.

## Files

| Path | What it is |
| --- | --- |
| `~/.local/share/app-manager/app-manager.py` | The program |
| `~/.local/bin/app-manager` | Command wrapper |
| `~/.local/share/applications/app-manager.desktop` | Launcher entry |
| `~/Applications/` | AppImages installed through App Manager |
| `~/.local/share/applications/appimage-*.desktop` | Launcher entries for those AppImages |
| `~/.config/app-manager/config.json` | Settings (`use_pkexec`, `include_aur`) |

## Troubleshooting

- **"Tkinter is missing"**: `sudo pacman -S tk`
- **The password popup never appears**: no polkit agent is running. Untick "Ask for my password in a popup" in the dialog so it opens a terminal instead.
- **Install fails with 404 errors**: your package list is out of date. Run `sudo pacman -Syu`, then try again.
- **"No AUR helper found"**: `sudo pacman -S paru` (on CachyOS), or install `yay`.
- **Health check says no SMART data**: reading SMART needs root (use the popup or `sudo smartctl -a /dev/nvme0n1`), and many USB sticks don't support it.
- **Package cache row says "needs pacman-contrib"**: `sudo pacman -S pacman-contrib`
- **An AppImage won't start**: install `fuse2` (`sudo pacman -S fuse2`).
- **Disk numbers look slightly off on btrfs**: that's how btrfs reports usage; the app marks those figures as approximate.
- **No icon in the launcher**: the entry uses the `system-software-install` icon from your icon theme; some themes don't include it.

## Limits

- Supports pacman and Flatpak only (Arch, CachyOS, EndeavourOS and similar). Other package managers aren't handled.
- It doesn't format or repartition disks, edit `fstab`, or manage network drives.
- AppImages don't get their own icon or menu entries, and App Manager only tracks AppImages it installed itself.
- Source archives (`.tar.gz`, `.zip`) and `.sh` installers are not handled.
- Flatpak runtime cleanup can't show its size before running.
