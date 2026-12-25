"""Courses (Classroom-style): a teacher creates a course (curriculum domains + uploaded materials),
students join it with a code, and the teacher sees analytics of what the enrolled students study.

- ``store``: MongoDB collections ``courses``, ``enrollments``, ``course_materials`` and the GridFS bucket
  ``course_files``.
- ``access``: ownership and enrollment guards (HTTP errors).
- ``analytics``: pure functions over already-fetched rows.
- ``materials``: upload, KG ingestion, download and delete of course files.
"""
