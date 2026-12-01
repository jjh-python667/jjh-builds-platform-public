# Approval identity

Compare authenticated subject identifiers before counting a review. The comparison uses NFKC normalization, case folding and whitespace trimming. A reviewer must have a nonempty identity that differs from the requester.

Requires Python 3.11 or later. Unzip the module and run `python -B -m unittest -v` in that directory.

```python
from approval_identity import independently_reviewed

assert not independently_reviewed("Operator", " operator ")
assert independently_reviewed("operator", "reviewer")
```

Call the helper with stable identities obtained from your authentication layer. Role permissions and reviewer eligibility belong to the application.
