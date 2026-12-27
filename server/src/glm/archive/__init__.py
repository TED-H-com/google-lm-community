"""Portable notebook archives: one verified file that holds a whole notebook database.

``export`` writes an archive from a consistent snapshot, ``verify``/``show`` read one without a
database, ``restore`` turns one back into a notebook, and ``backup`` rotates nightly files.
The file format is described in ``glm.archive.container`` and ``docs/api/archive.md``.
"""
