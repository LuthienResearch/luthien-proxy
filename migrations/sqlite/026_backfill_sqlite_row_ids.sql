-- ABOUTME: Gives existing conversation_events and request_logs rows an id and rebuilds
-- ABOUTME: the search index from the events that still exist.

UPDATE conversation_events SET id = lower(hex(randomblob(4)) || '-' || hex(randomblob(2)) || '-4' || substr(hex(randomblob(2)), 2) || '-' || substr('89ab', 1 + (abs(random()) % 4), 1) || substr(hex(randomblob(2)), 2) || '-' || hex(randomblob(6))) WHERE id IS NULL;

UPDATE request_logs SET id = lower(hex(randomblob(4)) || '-' || hex(randomblob(2)) || '-4' || substr(hex(randomblob(2)), 2) || '-' || substr('89ab', 1 + (abs(random()) % 4), 1) || substr(hex(randomblob(2)), 2) || '-' || hex(randomblob(6))) WHERE id IS NULL;

DELETE FROM conversation_events_fts;

INSERT INTO conversation_events_fts(session_id, event_id, content)
SELECT session_id, event_id, content FROM (
    SELECT
        ce.session_id AS session_id,
        ce.id AS event_id,
        TRIM(COALESCE((
            SELECT group_concat(t, ' ') FROM (
                SELECT json_extract(msg.value, '$.content') AS t
                FROM json_each(COALESCE(json_extract(ce.payload, '$.final_request.messages'), '[]')) AS msg
                WHERE json_extract(msg.value, '$.role') = 'user'
                  AND json_type(msg.value, '$.content') = 'text'
                UNION ALL
                SELECT json_extract(block.value, '$.text') AS t
                FROM json_each(COALESCE(json_extract(ce.payload, '$.final_request.messages'), '[]')) AS msg,
                     json_each(COALESCE(json_extract(msg.value, '$.content'), '[]')) AS block
                WHERE json_extract(msg.value, '$.role') = 'user'
                  AND json_type(msg.value, '$.content') = 'array'
                  AND json_extract(block.value, '$.type') = 'text'
                UNION ALL
                SELECT json_extract(ce.payload, '$.final_response.content') AS t
                WHERE json_type(ce.payload, '$.final_response.content') = 'text'
                UNION ALL
                SELECT json_extract(block.value, '$.text') AS t
                FROM json_each(COALESCE(json_extract(ce.payload, '$.final_response.content'), '[]')) AS block
                WHERE json_type(ce.payload, '$.final_response.content') = 'array'
                  AND json_extract(block.value, '$.type') = 'text'
            ) WHERE t IS NOT NULL AND t != ''
        ), '')) AS content
    FROM conversation_events ce
    WHERE ce.event_type = 'transaction.request_recorded'
) WHERE content != '';

INSERT INTO conversation_events_fts(conversation_events_fts) VALUES('optimize');
