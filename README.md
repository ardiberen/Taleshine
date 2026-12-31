# Audiobook Cleaner

Makes audiobooks easier to hear, especially in a car. It reduces rumble, boominess and hiss, sets an even volume, and keeps the chapters, cover and tags. Free, for Windows.

Works with `.m4b` and `.m4a` files, and turns a folder of `.mp3` files into one `.m4b` with a chapter per file.

Your original files are never changed. Each cleaned book is saved as a new file starting with `CLEANED_`.

## Install

1. Open the **Releases** page on the right and download `AudiobookCleaner-v…-windows.zip`.
2. Right-click the zip, choose **Extract All…**, and keep the folder somewhere easy to find.
3. Double-click `AudiobookCleaner.exe`.
4. The first time, click **Download** to get FFmpeg, the free audio tool the app uses (about 120 MB).

The app isn't code-signed, so Windows may show "Windows protected your PC". Click **More info**, then **Run anyway**. Only do this for the file from this page.

## Use

1. Drop books or folders on the **Run** page. Each one shows its loudness.
2. Try the settings on 30 seconds of a book on the **Preview** page.
3. Press **Start** on the **Run** page.

Every finished book is checked from start to end. **PASS** means the runtime, chapters, cover and main tags match the original and the sound plays without errors. If anything is wrong, the app says so and doesn't keep the file.

## Updating

The app checks GitHub once a day and tells you when there is a new version of it or of FFmpeg. You can turn this off in Settings. A new FFmpeg is tested on a sample before it replaces the old one. To update the app, delete its folder and unzip the new one; your settings are kept.

## Problems

Open an issue and attach the newest file from **Run > Open log folder**. The log includes the names and folders of your books, so remove anything private first.

## Building it yourself

Install Python 3.14 and run `build.bat`. To run the tests, put `ffmpeg.exe` and `ffprobe.exe` in a `tools` folder, then run `venv\Scripts\python -m unittest discover -s tests`.

MIT License. FFmpeg is a separate program under its own license, downloaded from [GyanD/codexffmpeg](https://github.com/GyanD/codexffmpeg).
