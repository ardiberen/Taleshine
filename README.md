# Taleshine

**Cleans up noisy, quiet or muddy audiobooks.**

It reduces rumble, boominess and hiss, sets an even volume, and keeps the chapters, cover and tags. It can also add chapters to a book that has none. Free, for Windows.

Works with `.m4b` and `.m4a` files, and turns a folder of `.mp3` files into one `.m4b` with a chapter per file. If a folder could hold several books, the app asks.

Your original files are never changed. Each cleaned book is saved as a new file starting with `CLEANED_`.

![Cleaning a few books](docs/run.png)

| Sound | Chapters | Details |
|---|---|---|
| ![Sound options](docs/audio.png) | ![Chapter list](docs/chapters.png) | ![Title, author and cover](docs/details.png) |

## Install

1. Open the **Releases** page on the right and download `Taleshine-v…-windows.zip`.
2. Right-click the zip, choose **Extract All…**, and keep the folder somewhere easy to find.
3. Double-click `Taleshine.exe`.
4. The first time, click **Download** to get FFmpeg, the free audio tool the app uses (about 105 MB).

The app isn't code-signed, so Windows may show "Windows protected your PC". Click **More info**, then **Run anyway**. Only do this for the file from this page.

## Use

1. Drop books or folders on the **Run** page. Each one shows its loudness.
2. On the **Audio** page, pick the preset that sounds most like your book, such as **Boomy voice** or **Whispers and shouts**. Not sure? Keep **Recommended**. You can also change single settings and save your own preset. Point at a **?** for an explanation.
3. Try the settings on 30 seconds of a book on the **Preview** page.
4. Press **Start** on the **Run** page.

Every finished book is checked from start to end. **PASS** means the runtime, chapters, cover and main tags match the original and the sound plays without errors. If anything is wrong, the app says so and doesn't keep the file.

## Add chapters

If a book has no chapters, the app asks when you press **Start**: it finds them, you check the list, and the cleaning carries on. To do it yourself, or for a book that is already cleaned:

1. Open the **Chapters** page and pick the book (the original or the `CLEANED_` file).
2. Press **Find chapters**. The app looks for long pauses and listens for "Chapter Five" or just "Five". The first time, it offers to download speech recognition (up to about 250 MB). It runs on your PC and works for books in English.
3. Check the list. Press ▶ to hear a spot, fix any titles, and untick what is wrong. Names are often misspelled.
4. Press **Use these chapters**. A book that is already cleaned gets them right away, without cleaning it again. Otherwise they are added when you press **Start**.

If you have a chapter list with times from the same recording, use **Paste a list…** instead.

## Change the title, author or cover

Open the **Details** page, pick the book, change what you like and press **Save details**. A book that is already cleaned gets them right away. Otherwise they are added when you press **Start**. Your original keeps its own.

## Updating

The app checks GitHub once a day and tells you when there is a new version of it or of FFmpeg. You can turn this off in Settings. A new FFmpeg is tested on a sample before it replaces the old one. To update the app, delete its folder and unzip the new one; your settings are kept.

## Problems

Open an issue and attach the newest file from **Run > Open log folder**. The log includes the names and folders of your books, so remove anything private first.

## Building it yourself

Install Python 3.14 and run `build.bat`. To run the tests, put `ffmpeg.exe` and `ffprobe.exe` in a `tools` folder, then run `venv\Scripts\python -m unittest discover -s tests`.

MIT License. Speech recognition uses the Whisper "base.en" model by OpenAI (MIT), downloaded from [ggerganov/whisper.cpp](https://huggingface.co/ggerganov/whisper.cpp). FFmpeg is a separate program under its own license, downloaded from [GyanD/codexffmpeg](https://github.com/GyanD/codexffmpeg).
