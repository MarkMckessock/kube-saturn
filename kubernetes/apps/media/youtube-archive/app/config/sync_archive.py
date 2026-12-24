"""Add every video in the first root to yt-dlp's archive.txt, so the download job never fetches it again."""
import os
from archive_metadata import ROOTS, log, scan


def main():
    path = ROOTS[0] / 'archive.txt'
    text = path.read_text() if path.exists() else ''
    known = {line.split()[1] for line in text.splitlines() if len(line.split()) == 2}
    missing = sorted(vid for vid, v in scan()[0].items() if 'video' in v['have'] and vid not in known)
    if missing:
        with open(path, 'a') as f:
            f.write(('\n' if text and not text.endswith('\n') else '') + ''.join(f'youtube {vid}\n' for vid in missing))
    log(f'{len(known)} videos already recorded, added {len(missing)}')


if __name__ == '__main__': main()
