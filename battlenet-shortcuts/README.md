# Battle.net Shortcuts

Desktop shortcuts for your installed Blizzard games on Linux. Each shortcut opens Battle.net right on the page of that game, so all that is left is to press **Play**.

For Battle.net installed through [Lutris](https://lutris.net).

![The window with two installed games](docs/screenshot.png)

## Features

- Finds installed games by reading Battle.net's own files. There is no hard-coded list of games.
- Puts shortcuts on the desktop and in the application menu, with the icon taken from the game.
- Can keep the shortcuts up to date automatically when you install or uninstall a game.
- A single Python file with no packages to install from PyPI.

## Requirements

- Battle.net installed through Lutris (the regular package, not the Flatpak)
- Python 3.10 or newer, PyYAML and GTK 3 with PyGObject
- systemd, for the automatic mode only

Lutris already depends on PyYAML and GTK, so they are usually installed.

## Usage

```
python3 battlenet-shortcuts.py
```

Tick the games you want and press **Apply**. Without a window:

| Command | What it does |
|---|---|
| `--list` | Lists the games found and changes nothing |
| `--all` | Creates all missing shortcuts and removes those of uninstalled games |
| `--auto-on` | Turns the automatic mode on |
| `--auto-off` | Turns it off again, the shortcuts stay |

## Automatic mode

A systemd user unit watches Battle.net's game list. About 20 seconds after it changes, shortcuts for new games are created and those of uninstalled games are removed. It also runs once at every login. A shortcut you delete yourself is not created again.

The automatic mode runs its own copy of the program, so you can move or delete the downloaded file. After an update, open the window of the new version once to refresh that copy.

## What it changes

- Adds one Lutris entry per game, with a copy of your Battle.net entry's settings
- Creates `.desktop` files on the desktop and in `~/.local/share/applications`
- Keeps icons, settings and backups in `~/.local/share/battlenet-shortcuts`

It never changes Battle.net or the games, and it only removes entries that use its own `launch_uid` command. The Lutris database is backed up before each change, and the last five backups are kept.

## Status

Used on Nobara Linux with Lutris 0.5.23, with World of Warcraft: Forever and Diablo III. Other games should work the same way but are untested. Reports are welcome.

Lutris has no official interface for adding entries from outside, so the program writes to its database directly. A future Lutris version could break this. If Lutris is open while entries are added, restart it to see them.

## Credits

The `launch_uid` command and the way the Battle.net catalog is read come from [battlenet-linux](https://github.com/FerMPY/battlenet-linux) by FerMPY (MIT License). That project can also start the games directly.

## License

[MIT](LICENSE)

This is an unofficial project. It is not affiliated with or endorsed by Blizzard Entertainment or Lutris. Battle.net and the names of the games are trademarks of their owners.
