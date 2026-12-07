"""PROTOTYPE (Epic #1074): what ty says about attributes read off a body.

Checked by tests/test_model_input_class.py with `ty check`; never run.
"""

from tests.static_fixtures.good_model_input_construction import TcArticleCreate

body = TcArticleCreate(title="x", body="b")
body.title  # line 9: ty accepts it as str (a known limit; refused at run time)
body.nope  # line 10: unresolved-attribute, still
