Introduction
==============

Computer environment setup script for Ubuntu and other platform.

Naming of the repo
--------------------

Hojo (from The Ten Foot Square Hut. 方丈), or The Ten Foot Square Hut.

That's almost exactly the size of the original author's (@130s) current office at his home. Also common with Hojoki is that from this tiny space, knowledge is compiled and distributed to the world (for me roboticis squad (exagge*)).

Usecases
====================

Initial setup for OS
--------------------

See `hut_10sqft package's doc <./hut_10sqft/doc/index.md>`_.

Automated Google Drive File Sorter
----------------------------------

See `Google Cloud & Gemini usage for gdrive_sorter <./hut_10sqft_lib/doc/gdrive_sorter.md>`_.

Run Python's tests
------------------

Python modules in this package can be tested via `colcon test <https://colcon.readthedocs.io/en/released/reference/verb/test.html/>`_, which requires sourcing `setup.bash`. Refer to `.github folder <.github/workflows/python-app.yml/>`_ for some CI setting that runs tests.

Repository content
==================
This repo contains multiple packages.
- [hut_10sqft_lib](./hut_10sqft_lib): Library/API-only package.
- [hut_10sqft](./hut_10sqft): Aimed to meet the original author's very specific usecases.

EoF
