-- A `review_arbitration` ruling is posted through the verdict poster (control
-- spec 045 US3, FR-010): its `review_posts` row fences the post like a
-- review's. The kind check of 0003 named the two review kinds only.
ALTER TABLE review_posts DROP CONSTRAINT IF EXISTS review_posts_kind_check;
ALTER TABLE review_posts ADD CONSTRAINT review_posts_kind_check
    CHECK (kind IN ('pr_review', 'pre_review', 'review_arbitration'));
