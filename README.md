# Flipside

A phone web app for playing Hitster with YouTube. Scan a card's QR code, turn the phone face-down, and the first 30 seconds of the song play with the title hidden.

## How it works

- `index.html` is the whole app. It reads QR codes with the camera ([jsQR](https://github.com/cozmo/jsQR), Apache-2.0, in `vendor/`), notices the flip with the motion sensor, and plays songs through the YouTube embedded player.
- `cards/<edition>.json` maps each card number to a YouTube video. `cards/index.json` lists every Hitster edition and how many of its cards are matched.
- The **Match songs** workflow builds those files. It reads the official Hitster card list (edition + card number → Spotify track), looks up each track's title and artist, and picks the official audio on YouTube Music, checking the video is allowed to play in other sites. Cards it wasn't sure about are listed in `cards/report.md`.

## Fixing a wrong song

Add the card to `data/overrides.json` and push. The workflow runs again by itself:

```json
{ "aaab0001": { "12": "dQw4w9WgXcQ" } }
```

The key is the edition code (shown in the app under the card number), then the card number, then the YouTube video id. Songs fixed inside the app with **Wrong song?** are saved on that phone only; **Settings › Copy list** gives them in this format.

## Matching more editions

Actions › Match songs › Run workflow, and enter edition codes such as `aaad0001,aaah0001`. Leave it blank to match every US and UK deck.

Not affiliated with Hitster or Jumbo. You need the physical cards to play.
