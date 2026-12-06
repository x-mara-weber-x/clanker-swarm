# Decision log

## 1. Titles are capped at 80 characters

- **Status:** applied
- **Affected:** docs/themes/notes.md
- **Context.** Long titles broke the listing's one line per note (R-DISPLAY-2).
- **Decision.** A title is at most 80 characters (R-NOTES-2).

## 2. Tags wait for a second display rule

- **Status:** deferred
- **Affected:** docs/themes/display.md
- **Context.** Tags were asked for; the listing shows titles only (R-DISPLAY-2).
- **Decision.** Tags, when they come, are shown after the title on the same line, and R-DISPLAY-2 is amended to say
  so.
