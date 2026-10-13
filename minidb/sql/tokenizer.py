"""SQL tokenizer: turns SQL text into a list of tokens.

Responsible for recognising keywords, identifiers, integer and quoted string
literals, operators, and punctuation, with positions for error messages.
Knows nothing about grammar or execution.
"""
