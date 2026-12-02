"""Game timing and scoring constants."""

# Per-row dollar values. Index [round_index][row]
# round 0 = single Jeopardy, round 1 = Double Jeopardy
MONIES = [
    [200, 400, 600, 800, 1000],
    [400, 800, 1200, 1600, 2000],
]

# Max daily double wager floor: max(player_score, DD_WAGER_FLOOR)
DD_WAGER_FLOOR = 1000

# How long after a clue is read before buzzers open (seconds)
BUZZER_DELAY = 0.5

# How long players have to buzz in once buzzers are open (seconds)
QUESTION_TIME = 10.0

# How long the remaining players have after a wrong answer (seconds)
REBUZZ_TIME = 5.0

# Final Jeopardy answer time (seconds)
FINAL_TIME = 30.0

# Max wager time for Final Jeopardy (seconds; 0 = no limit)
FINAL_WAGER_TIME = 0

MIN_PLAYERS = 1  # min to start a game
MAX_PLAYERS = 8
