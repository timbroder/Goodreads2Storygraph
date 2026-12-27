# Mac and Windows app

This page has two parts: help for people using the app, and notes for people building it.

## Using the app

### Installing

Download the file for your computer from the
[latest release](https://github.com/timbroder/Goodreads2Storygraph/releases/latest):

| Computer | File |
|---|---|
| Windows 10 or 11 | `Goodreads-to-StoryGraph-Windows.exe` |
| Mac with an M1 chip or newer | `Goodreads-to-StoryGraph-Mac-Apple-Silicon.dmg` |
| Older Mac with an Intel chip | `Goodreads-to-StoryGraph-Mac-Intel.dmg` |

Not sure which Mac you have? Open the Apple menu and choose **About This Mac**.

The app isn't registered with Microsoft or Apple yet, so your computer will warn you the first time:

- **Windows:** open the file. If you see "Windows protected your PC", click **More info**, then **Run anyway**.
- **Mac:** open the file and drag the app to **Applications**. Open it from there. When your Mac
  refuses, go to **System Settings > Privacy & Security**, scroll down, and click **Open Anyway**.

### Your first sync

1. Click **Sign In** next to Goodreads. A browser window opens. Sign in the way you normally do. The
   window closes by itself when you're done. If it stays open, click **I've signed in** in the app.
2. Do the same for StoryGraph.
3. Click **Sync Now** and say which books are already on StoryGraph.

Copying takes around half a minute per book, so a big library can take hours the first time. You can
stop whenever you like and carry on later. After that, only new and changed books are copied.

While it syncs, a browser window opens and works by itself. You can put other windows in front of it
and carry on using your computer, but don't close or minimize it.

Tick **Sync automatically every day** to have the app do this by itself. The browser window will
appear for each sync. To bring the app back, click its icon near the clock (Windows) or in the menu
bar (Mac).

### Your passwords and data

You sign in on Goodreads and StoryGraph themselves, so the app never sees your passwords. Your
computer remembers that you're signed in, like a browser does, and nothing is sent anywhere else.
**File > Start Over** signs you out.

### If something goes wrong

- **It keeps asking you to sign in.** Watch the browser window while it syncs. A site may be asking
  you to prove you're not a robot.
- **It can't get your library from Goodreads.** On Goodreads, go to **My Books > Import and export**
  and click **Export Library**. Then choose **File > Sync from a Goodreads Export File** in the app.
- **Anything else.** Choose **Help > Report a Problem** and describe what happened. The files in
  **Help > Open Logs Folder** can help, but they include book titles and pictures of the pages the
  app used, so look through them before sharing.

## Building the app

The app is a [Qt](https://doc.qt.io/qtforpython-6/) window (`desktop/`) around the same `sync`
package that the Docker service uses. It drives Chrome or Edge if either is installed, and downloads
its own copy of Chromium if not. The browser is always visible, because Goodreads stopped working with
a headless one.

```bash
pip install -r requirements-desktop.txt
python -m desktop                                   # Run it
python -m pytest                                    # Test it, against stand-ins for both sites
pyinstaller --noconfirm packaging/desktop.spec      # Package it for the system you're on
```

`.github/workflows/desktop.yml` tests, packages and installs the app on Windows and both kinds of Mac
for every pull request that touches it. The installers are attached to each run.

### Releasing

1. Set `__version__` in `desktop/__init__.py` and merge that.
2. Tag it and push the tag: `git tag v0.1.0 && git push origin v0.1.0`.
3. The workflow makes a draft release with the installers. Try them, then publish it.

### Signing

The installers aren't signed, which is why people see the warnings above. Removing them needs an
[Apple Developer](https://developer.apple.com/programs/) membership to sign and notarize the Mac app,
and a code signing certificate or [Azure Artifact Signing](https://azure.microsoft.com/products/artifact-signing)
for Windows.
