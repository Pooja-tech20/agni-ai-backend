Agni AI background sound assets

Converted from the four user-supplied MP3/MPEG audio files.
All assets are mono, 16 kHz, 16-bit PCM WAV for LiveKit's 20 ms mixer.

Copy these four WAV files into the backend's assets/background_sounds/ directory,
replacing the old assets with the same names:
  cafe.wav
  office.wav
  restaurant.wav
  street.wav

Do not configure a global default sound in .env.local. The API must pass each
agent's selected background_sound into its worker environment per session;
when absent, it must explicitly pass "none".
