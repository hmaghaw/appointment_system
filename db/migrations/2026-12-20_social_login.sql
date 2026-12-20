-- Social sign-in (Google, LinkedIn, Microsoft) for the PolyDial account API.
-- Safe to run more than once. Run against appointment_db before deploying the new API:
--   mysql -h $DB_HOST -u $DB_USER -p appointment_db < db/migrations/2026-12-20_social_login.sql

-- 1. One row per linked sign-in method, so a user can have Google and LinkedIn and a password.
--    user_id must use the same character set and collation as users.id for the foreign key, so read them.
SELECT CHARACTER_SET_NAME, COLLATION_NAME INTO @id_charset, @id_collation
FROM information_schema.COLUMNS
WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'users' AND COLUMN_NAME = 'id';

SET @sql := CONCAT(
    'CREATE TABLE IF NOT EXISTS user_identities (',
    '  id               INT AUTO_INCREMENT PRIMARY KEY,',
    '  user_id          VARCHAR(50)  NOT NULL,',
    '  provider         VARCHAR(30)  NOT NULL,',
    '  provider_user_id VARCHAR(255) NOT NULL,',
    '  email            VARCHAR(255) NULL,',
    '  created_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP,',
    '  CONSTRAINT uq_user_identities_provider_sub UNIQUE (provider, provider_user_id),',
    '  CONSTRAINT fk_user_identities_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,',
    '  INDEX idx_user_identities_user (user_id)',
    ') ENGINE=InnoDB DEFAULT CHARSET=', @id_charset, ' COLLATE=', @id_collation
);
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 2. users.auth_provider only allowed google/facebook/apple. Replace that check so linkedin and microsoft fit.
--    The old check has a generated name (users_chk_N), so look it up.
SET @old_check := (
    SELECT cc.CONSTRAINT_NAME
    FROM information_schema.CHECK_CONSTRAINTS cc
    JOIN information_schema.TABLE_CONSTRAINTS tc
      ON tc.CONSTRAINT_SCHEMA = cc.CONSTRAINT_SCHEMA AND tc.CONSTRAINT_NAME = cc.CONSTRAINT_NAME
    WHERE cc.CONSTRAINT_SCHEMA = DATABASE()
      AND tc.TABLE_NAME = 'users'
      AND tc.CONSTRAINT_TYPE = 'CHECK'
      AND cc.CONSTRAINT_NAME NOT IN ('check_auth_method', 'users_auth_provider_chk')
      AND cc.CHECK_CLAUSE LIKE '%auth_provider%'
    LIMIT 1
);
SET @sql := IF(@old_check IS NULL, 'DO 0', CONCAT('ALTER TABLE users DROP CHECK `', @old_check, '`'));
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

SET @has_new := (
    SELECT COUNT(*) FROM information_schema.TABLE_CONSTRAINTS
    WHERE CONSTRAINT_SCHEMA = DATABASE() AND TABLE_NAME = 'users' AND CONSTRAINT_NAME = 'users_auth_provider_chk'
);
SET @sql := IF(@has_new > 0, 'DO 0',
    'ALTER TABLE users ADD CONSTRAINT users_auth_provider_chk CHECK (auth_provider IN (
        ''email'', ''google'', ''linkedin'', ''microsoft'', ''facebook'', ''apple'',
        ''email,google'', ''email,linkedin'', ''email,microsoft'', ''email,facebook'', ''email,apple''))');
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 3. Carry over users who already signed in with Google through the old flow.
INSERT IGNORE INTO user_identities (user_id, provider, provider_user_id, email)
SELECT id, 'google', social_id, email FROM users
WHERE social_id IS NOT NULL AND auth_provider LIKE '%google%';
