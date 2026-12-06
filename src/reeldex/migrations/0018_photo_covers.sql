UPDATE entries e
SET cover_image_id = (
    SELECT i.id FROM entry_images i
    WHERE i.entry_id = e.id AND i.user_id = e.user_id
    ORDER BY i.created_at, i.id LIMIT 1
)
WHERE e.cover_image_id IS NULL
  AND EXISTS (
      SELECT 1 FROM entry_images i WHERE i.entry_id = e.id AND i.user_id = e.user_id
  );
