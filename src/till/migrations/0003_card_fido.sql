-- Member keys (spec 4.4): a FIDO2 key carries the card id in a resident
-- credential. A read verifies the assertion against the credential public key
-- and id stored here from the `card_added` event. Both are NULL for a DESFire
-- card. Rebuildable from events alone, like the rest of the cards projection.

ALTER TABLE cards ADD COLUMN fido_credential_id TEXT;  -- base64url
ALTER TABLE cards ADD COLUMN fido_public_key    TEXT;  -- base64url COSE key
