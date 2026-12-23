# HarnessBench Task Sources

The task directories in this folder are copied from:

- Repository: <https://github.com/Qihoo360/harness-bench>
- Revision: `1025086a446653702b80cfb48babbeec35db6b2c`
- Intended use: research evaluation of the XBot harness

This snapshot contains 106 tasks, including image tasks 008 and 013.
Inspect runs the tasks and calls the official HarnessBench process grader.
`../grading/default_rubric.py` is copied from the same revision.

`xbot-background-shell` is an XBot-specific task stored alongside the imported
subset. It evaluates the session-owned background shell and notification flow
and is not part of HarnessBench.
