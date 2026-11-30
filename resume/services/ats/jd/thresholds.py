"""Every magic number in the JD matcher, in one place."""

# --- n-gram selection -------------------------------------------------------
MAX_NGRAM_WORDS = 4          # scan windows up to this many tokens
MAX_PLAIN_PHRASE_WORDS = 2   # phrases with no stopword may be this long
MAX_SELECTED_TERMS = 35      # the report keeps the top N by weight

# --- weighting --------------------------------------------------------------
REQUIREMENTS_BOOST = 1.5     # terms under a requirements heading
KNOWN_SKILL_BOOST = 2        # a name the curated skill list recognises
PHRASE_BONUS_PER_WORD = 0.4  # each extra word makes a phrase more specific

# --- stuffing ---------------------------------------------------------------
# Deliberately hard to trigger: all three conditions must hold. The density
# condition is what keeps this honest — a specialist repeats their own field far
# more than a posting does (a Unity developer writes "Unity" in every role while
# the posting writes it once), so ratio-to-posting alone accuses honest resumes.
STUFFING_MIN_COUNT = 8       # absolute floor
STUFFING_MULTIPLIER = 5      # >= 5x the posting's own usage
STUFFING_MIN_DENSITY = 0.015  # >= 1.5% of all resume tokens
