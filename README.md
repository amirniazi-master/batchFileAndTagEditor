# Batch File and Tag Editor

A fast, accessible set of batch file management, metadata tagging, and audio conversion tools for NVDA. All processing runs locally through a built-in native helper (`BatchTagHelper.exe`) with no external downloads or FFmpeg installation required.

## Features

This add-on provides three tools under the Batch File and Tag Editor category in NVDA's Input Gestures dialog (no default keyboard shortcuts are assigned so they do not conflict with your existing gestures):

1. Batch File renamer : Rename multiple audio and `.txt` files at once and optionally replace text inside `.txt` files, complete with a live preview before applying changes.
2. Audio Tag Editor: View, edit, or delete metadata tags (`Title`, `Artist`, `Album`, `Genre`, `Year`, `Track number`, and `Comment`) for a single audio file or an entire batch (supports MP3, FLAC, OGG, M4A, and WAV), with an option to rename files based on their title tag.
3. Batch Audio Converter: Convert multiple audio files between MP3, WAV, FLAC, OGG, M4A (AAC), and Opus with customizable bitrate, channel mode, sample rate, and metadata preservation.

## Usage

1. Open the NVDA menu -> Preferences -> Input Gestures...
2. Expand the Batch File and Tag Editor category.
3. Assign your preferred keyboard shortcuts to the three commands and press OK.

## Note on Folder Selection Dialogs

Ideally, folder pickers would display existing files inside directories for verification while retaining focus on the exited folder when navigating up. However, due to a built-in Windows limitation in the standard Explorer folder picker (`IFileOpenDialog` / `FOS_PICKFOLDERS`), files inside folders are hidden and focus resets to the top of the list upon navigating up. This behavior comes directly from Windows itself rather than the add-on.
