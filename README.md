# 📚 Audible Library Backup

Save a copy of the audiobooks you own on Audible to your computer, with a few clicks.
No installing, no command line.

> Not affiliated with Audible or Amazon. Only for books in your own account.

## How to use it

### 1. Download the app

Go to the **[Releases page](../../releases/latest)** and download the file for your computer:

| Your computer | File to download |
|---|---|
| Windows | `AudibleLibraryBackup-Windows.exe` |
| Mac | `AudibleLibraryBackup-macOS` |
| Linux | `AudibleLibraryBackup-Linux` |

### 2. Open it

- **Windows:** double-click the file. If you see *"Windows protected your PC"*, click **More info → Run anyway**.
  (This appears because the app isn't from a big company that paid for a certificate.)
- **Mac:** right-click the file → **Open** → **Open**. If it says it's from an unidentified developer, go to
  **System Settings → Privacy & Security** and click **Open Anyway**.
  If double-clicking does nothing, open **Terminal**, type `chmod +x ` (with a space), drag the file into the window, and press Enter. Then try again.
- **Linux:** right-click → Properties → allow running as a program, then double-click it.

A small window opens (keep it open) and your web browser shows the app.

### 3. Connect your Audible account

1. Choose your Audible store (for example *United States*) and click **Next**.
2. Click **Open Amazon sign-in** and sign in on Amazon's own website.
   Your password goes only to Amazon, never to this app.
3. Afterwards Amazon shows a **"Page not found"** page. **That's normal.**
   Copy the whole web address from that tab's address bar.
4. Paste it into the app and click **Connect my account**.

You only need to do this once.

### 4. Download your books

Click **Download all books**, or **Download** next to a single book.
Books you've already downloaded are marked **✓ On disk** and skipped by "Download all",
so it's safe to come back later and click **Download all books** again to get new purchases.

To save books somewhere else, type a new path in **Download folder** and click **Change**.
Click **Open download folder** to see the files.

When you're finished, click **Quit**.

### 5. Convert books (optional)

Next to each book you can pick a format — **M4A** or **MP3** — and click **Convert**.
The converted file is saved next to the original in the book's folder.

- **M4A** copies the audio over without re-encoding, so it's fast and keeps the original quality.
- **MP3** re-encodes the audio to 128 kbit/s MP3.

FFmpeg is bundled with the app, so there's nothing extra to install. (If you run from source, you need
[FFmpeg](https://ffmpeg.org/download.html) on your system.) The bundled macOS build is for Apple Silicon Macs.

## What you get

Each book is saved in its own folder inside the download folder (**Audible Library** in your home
folder by default; change it in the app), in Audible's own format (`.aax`, or `.aaxc` plus a
`.voucher` file) along with its cover, chapter list and any companion PDF.

## Privacy

- The app runs only on your computer, on an address that other devices can't reach.
- It talks only to Amazon/Audible.
- Your sign-in is saved on your computer so you don't have to sign in again. **Sign out**
  disconnects the app from your Amazon account and deletes it.
  (You can also see and remove it on Amazon under *Your Devices*.)

## For developers

Run from source (Python 3.10+, plus `ffmpeg` on your system for conversions):
`./start-linux.sh`, `./start-mac.command`, or `start-windows.bat`.

Conversions are run with [ffmpy](https://github.com/axiacore/ffmpy). The release builds bundle a static
FFmpeg binary (from [ffmpeg-static](https://github.com/eugeneware/ffmpeg-static)) inside the executable.

The apps on the Releases page are built by GitHub Actions ([`build.yml`](.github/workflows/build.yml))
whenever a version tag is pushed:

```bash
git tag v1.0.0
git push origin v1.0.0
```

Built on [audible](https://github.com/mkb79/Audible), [audible-cli](https://github.com/mkb79/audible-cli) by mkb79, and [ffmpy](https://github.com/axiacore/ffmpy).

## License

[AGPL-3.0](LICENSE), the same license as the libraries it's built on.
