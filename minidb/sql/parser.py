"""SQL parser: turns a token list into an AST.

Responsible for the mini SQL grammar (CREATE TABLE, INSERT, SELECT ... WHERE,
DELETE, BEGIN, COMMIT, ROLLBACK) and for clear syntax errors. Produces plain
AST objects; does not touch storage.
"""
