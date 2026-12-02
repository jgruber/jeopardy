Sound effects, transcoded from the upstream JParty WAVs in
https://github.com/stuartthomas25/JParty/tree/master/jparty/data (GPL-3)
with ffmpeg at `-codec:a libmp3lame -q:a 4` to keep the repo small:

  theme.mp3       (= upstream intro.wav)  — welcome / lobby theme
  dd.mp3          Daily Double sting
  rightanswer.mp3 short "correct!" ding for each correctly answered clue
  incorrect.mp3   short "wrong" buzz for each incorrect answer
  applause.mp3    long applause, saved for the end-of-game winner reveal
  stumped.mp3     nobody got it (time expired, nobody buzzed)
  final.mp3       (reserved; leftover from upstream)
  final_thinking.mp3  30-second Final Jeopardy "think" music — plays
                  while players are typing their answer and stops the
                  moment judging begins.
  board_fill.mp3  (reserved; board-fill whoosh)

Delete any file to fall back to a synthesized Web Audio placeholder, or
drop a file at the same path to use your own clip. The audio elements
that load these paths live in templates/host.html (dd / applause /
stumped) and templates/board.html (all of the above).
