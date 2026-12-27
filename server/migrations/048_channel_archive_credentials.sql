-- Channel bindings and pairing codes grant access and travel only with credentials.
comment on table channel_bindings is 'glm:archive=credential - channel chat authorization'
-- statement
comment on table channel_pairings is 'glm:archive=credential - channel pairing capabilities'
