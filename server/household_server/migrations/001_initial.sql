-- Schema of the household server. Dates and times are UTC. A file already applied never changes: add a new one.
-- "IF NOT EXISTS" lets the file run again if it stopped half way.

CREATE TABLE IF NOT EXISTS conversations (
  id CHAR(36) CHARACTER SET ascii NOT NULL PRIMARY KEY,
  user_id VARCHAR(64) NOT NULL,
  title VARCHAR(200) NOT NULL DEFAULT '',
  -- In dollars, like the account of the month; the currency shown is computed when it is shown.
  cost_usd DECIMAL(12,6) NOT NULL DEFAULT 0,
  created_at DATETIME(3) NOT NULL DEFAULT UTC_TIMESTAMP(3),
  updated_at DATETIME(3) NOT NULL DEFAULT UTC_TIMESTAMP(3),
  KEY by_user (user_id, updated_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE IF NOT EXISTS messages (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  conversation_id CHAR(36) CHARACTER SET ascii NOT NULL,
  role ENUM('user','assistant') NOT NULL,
  text MEDIUMTEXT NOT NULL,
  data JSON NULL,
  created_at DATETIME(3) NOT NULL DEFAULT UTC_TIMESTAMP(3),
  KEY by_conversation (conversation_id, id),
  CONSTRAINT messages_conversation FOREIGN KEY (conversation_id) REFERENCES conversations (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- The name of people who deleted conversations. Usually it is read from their messages.
CREATE TABLE IF NOT EXISTS people (
  user_id VARCHAR(64) NOT NULL PRIMARY KEY,
  name VARCHAR(60) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- Every write is one operation, undone at most once. previous_state holds what is needed to go back.
CREATE TABLE IF NOT EXISTS operations (
  id CHAR(36) CHARACTER SET ascii NOT NULL PRIMARY KEY,
  conversation_id CHAR(36) CHARACTER SET ascii NULL,
  author VARCHAR(64) NOT NULL,
  summary VARCHAR(500) NOT NULL,
  previous_state JSON NULL,
  undone_at DATETIME(3) NULL,
  created_at DATETIME(3) NOT NULL DEFAULT UTC_TIMESTAMP(3),
  KEY by_date (created_at),
  CONSTRAINT operations_conversation FOREIGN KEY (conversation_id) REFERENCES conversations (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE IF NOT EXISTS entries (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  type ENUM('recipe','maintenance','problem','procedure','item','contact','place','note') NOT NULL,
  title VARCHAR(255) NOT NULL,
  text MEDIUMTEXT NOT NULL,
  data JSON NULL,
  status ENUM('active','resolved','archived') NOT NULL DEFAULT 'active',
  place VARCHAR(120) NULL,
  keywords TEXT NOT NULL DEFAULT '',
  version INT UNSIGNED NOT NULL DEFAULT 1,
  created_by VARCHAR(64) NOT NULL,
  created_at DATETIME(3) NOT NULL DEFAULT UTC_TIMESTAMP(3),
  updated_at DATETIME(3) NOT NULL DEFAULT UTC_TIMESTAMP(3),
  KEY by_type (type, status, updated_at),
  FULLTEXT KEY search (title, text, keywords)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE IF NOT EXISTS entry_versions (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  entry_id BIGINT UNSIGNED NOT NULL,
  version INT UNSIGNED NOT NULL,
  content JSON NOT NULL,
  action ENUM('create','update','undo') NOT NULL,
  author VARCHAR(64) NOT NULL,
  operation_id CHAR(36) CHARACTER SET ascii NULL,
  created_at DATETIME(3) NOT NULL DEFAULT UTC_TIMESTAMP(3),
  UNIQUE KEY entry_version (entry_id, version),
  CONSTRAINT versions_entry FOREIGN KEY (entry_id) REFERENCES entries (id),
  CONSTRAINT versions_operation FOREIGN KEY (operation_id) REFERENCES operations (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE IF NOT EXISTS events (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  entry_id BIGINT UNSIGNED NOT NULL,
  description TEXT NOT NULL,
  happened_on DATE NOT NULL,
  author VARCHAR(64) NOT NULL,
  done_by VARCHAR(120) NULL,
  cost DECIMAL(12,2) NULL,
  undone BOOLEAN NOT NULL DEFAULT FALSE,
  operation_id CHAR(36) CHARACTER SET ascii NULL,
  created_at DATETIME(3) NOT NULL DEFAULT UTC_TIMESTAMP(3),
  KEY by_entry (entry_id, happened_on),
  FULLTEXT KEY search (description),
  CONSTRAINT events_entry FOREIGN KEY (entry_id) REFERENCES entries (id),
  CONSTRAINT events_operation FOREIGN KEY (operation_id) REFERENCES operations (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE IF NOT EXISTS due_dates (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  entry_id BIGINT UNSIGNED NOT NULL,
  title VARCHAR(255) NOT NULL,
  next_date DATE NOT NULL,
  every_days INT UNSIGNED NULL,
  every_months INT UNSIGNED NULL,
  status ENUM('active','completed','cancelled') NOT NULL DEFAULT 'active',
  operation_id CHAR(36) CHARACTER SET ascii NULL,
  KEY by_date (status, next_date),
  CONSTRAINT due_dates_one_repeat CHECK (every_days IS NULL OR every_months IS NULL),
  CONSTRAINT due_dates_entry FOREIGN KEY (entry_id) REFERENCES entries (id),
  CONSTRAINT due_dates_operation FOREIGN KEY (operation_id) REFERENCES operations (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE IF NOT EXISTS links (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  entry_id BIGINT UNSIGNED NOT NULL,
  other_entry_id BIGINT UNSIGNED NULL,
  entity_id VARCHAR(255) NULL,
  relation VARCHAR(120) NOT NULL DEFAULT '',
  undone BOOLEAN NOT NULL DEFAULT FALSE,
  operation_id CHAR(36) CHARACTER SET ascii NULL,
  KEY by_entry (entry_id),
  KEY by_other_entry (other_entry_id),
  CONSTRAINT links_one_target CHECK ((other_entry_id IS NULL) <> (entity_id IS NULL)),
  CONSTRAINT links_entry FOREIGN KEY (entry_id) REFERENCES entries (id),
  CONSTRAINT links_other_entry FOREIGN KEY (other_entry_id) REFERENCES entries (id),
  CONSTRAINT links_operation FOREIGN KEY (operation_id) REFERENCES operations (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- The same file uploaded by two people is two attachments, one each: until it is linked to an entry an attachment belongs to
-- the chat of who uploaded it. On disk the content is kept once.
CREATE TABLE IF NOT EXISTS attachments (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  entry_id BIGINT UNSIGNED NULL,
  name VARCHAR(255) NOT NULL,
  mime VARCHAR(120) NOT NULL,
  size BIGINT UNSIGNED NOT NULL,
  sha256 CHAR(64) CHARACTER SET ascii NOT NULL,
  path VARCHAR(255) NOT NULL,
  extracted_text MEDIUMTEXT NOT NULL DEFAULT '',
  created_by VARCHAR(64) NOT NULL,
  created_at DATETIME(3) NOT NULL DEFAULT UTC_TIMESTAMP(3),
  UNIQUE KEY by_content (sha256, created_by),
  KEY by_entry (entry_id),
  FULLTEXT KEY search (name, extracted_text),
  CONSTRAINT attachments_entry FOREIGN KEY (entry_id) REFERENCES entries (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

CREATE TABLE IF NOT EXISTS daily_usage (
  day DATE NOT NULL PRIMARY KEY,
  input_tokens BIGINT UNSIGNED NOT NULL DEFAULT 0,
  cached_tokens BIGINT UNSIGNED NOT NULL DEFAULT 0,
  output_tokens BIGINT UNSIGNED NOT NULL DEFAULT 0,
  cost_usd DECIMAL(12,6) NOT NULL DEFAULT 0
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- Camera pictures and clips shown in a conversation. Only the reference: the content stays in Frigate.
CREATE TABLE IF NOT EXISTS media (
  id CHAR(32) CHARACTER SET ascii NOT NULL PRIMARY KEY,
  conversation_id CHAR(36) CHARACTER SET ascii NOT NULL,
  type ENUM('image','clip') NOT NULL,
  camera VARCHAR(64) NOT NULL,
  start_at DOUBLE NOT NULL,
  end_at DOUBLE NULL,
  label VARCHAR(64) NOT NULL DEFAULT '',
  event_id VARCHAR(64) NULL,
  created_at DATETIME(3) NOT NULL DEFAULT UTC_TIMESTAMP(3),
  CONSTRAINT media_conversation FOREIGN KEY (conversation_id) REFERENCES conversations (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- Internet addresses seen in each conversation, the only ones the assistant may open, and recipes read from the pages.
-- The text of the pages is not kept.
CREATE TABLE IF NOT EXISTS web_pages (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  conversation_id CHAR(36) CHARACTER SET ascii NOT NULL,
  url VARCHAR(1500) NOT NULL DEFAULT '',
  addresses JSON NOT NULL,
  recipes JSON NULL,
  created_at DATETIME(3) NOT NULL DEFAULT UTC_TIMESTAMP(3),
  KEY by_conversation (conversation_id, id),
  CONSTRAINT web_pages_conversation FOREIGN KEY (conversation_id) REFERENCES conversations (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- What the nightly tidy-up proposes. Nothing changes without the yes of a person.
CREATE TABLE IF NOT EXISTS proposals (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  type ENUM('duplicate','contradiction','link','due_date') NOT NULL,
  summary VARCHAR(500) NOT NULL,
  reason VARCHAR(1000) NOT NULL,
  -- {"entry id": version} and {"due date id": how it was}: if they change the proposal is no longer valid.
  entries JSON NOT NULL,
  due_dates JSON NOT NULL,
  -- [{tool, arguments}], the same shape as the writing tools of the chat.
  changes JSON NOT NULL,
  -- Type, tools and entries: recognises the same proposal written with other words.
  fingerprint CHAR(64) CHARACTER SET ascii NOT NULL,
  status ENUM('new','applied','ignored') NOT NULL DEFAULT 'new',
  operation_id CHAR(36) CHARACTER SET ascii NULL,
  created_at DATETIME(3) NOT NULL DEFAULT UTC_TIMESTAMP(3),
  KEY by_status (status, id),
  KEY by_fingerprint (fingerprint),
  CONSTRAINT proposals_operation FOREIGN KEY (operation_id) REFERENCES operations (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;

-- One round per night.
CREATE TABLE IF NOT EXISTS tidy_ups (
  day DATE NOT NULL PRIMARY KEY,
  started_at DATETIME(3) NOT NULL,
  result VARCHAR(40) NOT NULL,
  proposals INT UNSIGNED NOT NULL DEFAULT 0,
  cost_usd DECIMAL(12,6) NOT NULL DEFAULT 0
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_uca1400_ai_ci;
