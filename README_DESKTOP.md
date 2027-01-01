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

1. Click **Add Account**. Give it a name, then enter the email and password for Goodreads and for
   StoryGraph.
2. Click **Sync Now** and say which books are already on StoryGraph.

If you use two-factor codes, sign in with Apple, or don't want to save a password, leave the email and
password empty. Then click **Sign In** next to each site and sign in the way you normally do, in the
browser window that opens. The window closes by itself when you're done. If it stays open, click
**I've signed in** in the app.

Copying takes around half a minute per book, so a big library can take hours the first time. You can
stop whenever you like and carry on later. After that, only new and changed books are copied.

Read dates are copied too. If you've already given a book a different date on StoryGraph, the app
leaves yours alone.

While it syncs, a browser window opens and works by itself. You can put other windows in front of it
and carry on using your computer, but don't close or minimize it.

Tick **Sync automatically every day** to have the app do this by itself. The browser window will
appear for each sync. To bring the app back, click its icon near the clock (Windows) or in the menu
bar (Mac).

### If your shelves don't match

Choose **File > Compare with StoryGraph Again**. The app asks for a new export from StoryGraph, then
copies any books that are missing and moves the ones that are further along on Goodreads, such as from
"to read" to "currently reading". It leaves books alone if they're further along on StoryGraph, or if
they're only on StoryGraph, so move those yourself.

### Trying it on a few books

Tick **File > Test Mode: Stop After 5 Books** to check the results before copying everything. It applies
to each account you sync, but not to the daily sync, and turns itself off when you quit the app. To copy
the rest, untick it and sync again.

### More than one person

Click **Add Account** for each person. **Sync Now** and the daily sync go through all of them in turn,
and each person's books and logins are kept apart. Click **Edit** to change a login or remove someone.

### Updating

When there's a new version, the app says so at the top of its window, and with a notification if the
window is closed. Click **Update Now**. The app downloads the new version, closes, and opens again a
moment later with your accounts still there. To look for one yourself, choose
**Help > Check for Updates**.

On a Mac you may be asked two things, because the app isn't registered with Apple:

- To let the app change other apps. Allow it in **System Settings > Privacy & Security > App
  Management**, then update again.
- To let the new version use the passwords the old one saved. Enter your Mac's password and click
  **Always Allow**.

### Your passwords and data

Passwords are saved in your Mac's Keychain or in Windows Credential Manager, and only used to sign in to
the site they belong to. Your computer also remembers that you're signed in, like a browser does.
Nothing is sent anywhere else. Once a day the app asks GitHub whether there's a new version.

To delete an account's passwords and records, click **Edit**, then **Remove Account**. Do that before
you delete the app from a Mac. Uninstalling on Windows deletes the passwords for you.

### If something goes wrong

- **It can't sign in with your password.** Click **Sign In** and do it yourself in the browser window. The
  site may want a code. If you've changed your password, click **Edit** to update it.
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

Publishing is what offers the update to everyone who has the app (`desktop/updater.py`). It looks at the
release marked "latest" and ignores drafts and pre-releases. It finds the installers by name and checks
them against the checksums GitHub records, so don't rename them.

### Signing

The installers aren't signed, which is why people see the warnings above and why Macs ask questions after
an update. Removing them needs an
[Apple Developer](https://developer.apple.com/programs/) membership to sign and notarize the Mac app,
and a code signing certificate or [Azure Artifact Signing](https://azure.microsoft.com/products/artifact-signing)
for Windows.
