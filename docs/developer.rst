.. currentmodule:: pydfm

=================
Developer's notes
=================

Source code
~~~~~~~~~~~

The source code is currently `available on GitHub`_ under the terms and
conditions of the :ref:`MIT license <license>`. Fork away!


Bug reports
~~~~~~~~~~~

To search for bugs or report them, please use the PyDFM Bug Tracker at:

    https://github.com/jeremiedecock/pydfm/issues



Contribute
~~~~~~~~~~

PyDFM is written for Python 3.13 and later, with the standard library only, and its
development tools come from Debian 13 packages (no PyPI): ``black`` and ``isort`` (format),
``pylint`` (lint), ``mypy`` (strict type checking), ``pytest`` with ``pytest-cov`` and
``hypothesis`` (tests). Their configuration is in ``pyproject.toml``; ``just`` lists the
recipes that run them.

`PLAN.md`_ holds the verified defects and the evolution plan. Every defect has a regression
test in ``tests/test_regressions.py`` (marked ``xfail`` until it is fixed), the analysis is
checked against a brute-force oracle on random trees (``tests/test_oracle.py``), and golden
reports record the results on ``tests/data/test1`` ... ``test6`` (regenerated with
``PYDFM_UPDATE_GOLDEN=1``).


Changes
~~~~~~~

.. include:: ../CHANGES.rst
   :start-line: 2


.. _available on GitHub: https://github.com/jeremiedecock/pydfm
.. _PLAN.md: https://github.com/jeremiedecock/pydfm/blob/master/PLAN.md

