Drop these files here to replace the fallback Web Audio beeps with real audio:

  theme.mp3     — intro / lobby theme
  dd.mp3        — Daily Double sting
  applause.mp3  — correct-answer applause
  stumped.mp3   — nobody got it
  final.mp3     — Final Jeopardy "think" music

Any missing file is replaced at runtime by a synthesized placeholder, so the
game is playable without installing any assets. The audio elements that load
these paths live in templates/host.html.
