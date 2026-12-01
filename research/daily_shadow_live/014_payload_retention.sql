-- Bounded raw retention. Immutable forecasts, heads, vectors and outcomes stay intact.
BEGIN;
DO $$ BEGIN IF current_database()<>'alpha_shadow_research' THEN RAISE EXCEPTION 'ISOLATED_DATABASE_REQUIRED'; END IF; END $$;
ALTER TABLE alpha_licensed_v3.payloads ADD COLUMN archived_at timestamptz;
ALTER TABLE alpha_licensed_v3.payloads ALTER COLUMN archived_at SET DEFAULT clock_timestamp();
CREATE INDEX payload_retention_order ON alpha_licensed_v3.payloads(archived_at,id);
CREATE OR REPLACE FUNCTION alpha_research_v3.save_payload(pid uuid,cid uuid,encrypted bytea,expires timestamptz,rev text) RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,alpha_research_v3,alpha_licensed_v3,pg_temp AS $$
DECLARE old uuid; BEGIN
 IF authorized(cid) IS DISTINCT FROM true THEN RAISE EXCEPTION 'LICENSE_OR_TTL_BLOCK'; END IF;
 IF expires> (SELECT (body->>'raw_until')::timestamptz FROM contracts WHERE id=cid) OR expires<=clock_timestamp() THEN RAISE EXCEPTION 'TTL_OUTSIDE_LICENSE'; END IF;
 -- Serialize same revision and retention, including readers taking the same lock.
 PERFORM pg_advisory_xact_lock(280014);
 SELECT id INTO old FROM payloads WHERE contract_id=cid AND revision=rev AND expires_at>clock_timestamp();
 IF FOUND THEN RETURN old; END IF;
 DELETE FROM payloads WHERE contract_id=cid AND revision=rev AND expires_at<=clock_timestamp();
 INSERT INTO payloads(id,contract_id,ciphertext,expires_at,revision) VALUES(pid,cid,encrypted,expires,rev);RETURN pid;
END $$;
CREATE OR REPLACE FUNCTION alpha_research_v3.load_payload(pid uuid) RETURNS bytea LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,alpha_research_v3,alpha_licensed_v3,pg_temp AS $$
DECLARE r payloads; BEGIN
 PERFORM pg_advisory_xact_lock_shared(280014);
 SELECT * INTO STRICT r FROM payloads WHERE id=pid;
 IF authorized(r.contract_id) IS DISTINCT FROM true OR r.expires_at<=clock_timestamp() THEN RAISE EXCEPTION 'LICENSE_OR_TTL_BLOCK'; END IF;
 RETURN r.ciphertext;
END $$;
CREATE OR REPLACE FUNCTION alpha_research_v3.expire_payloads() RETURNS int LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,alpha_research_v3,alpha_licensed_v3,pg_temp AS $$
DECLARE n int; BEGIN
 PERFORM pg_advisory_xact_lock(280014);
 -- Existing rows keep NULL and are excluded from age-only deletion until repacked.
 -- Seven days retain operational raw inputs; compact immutable forecast records
 -- and licensed source hashes remain after raw erasure, as under expiry already.
 WITH selected AS (
  SELECT id FROM payloads p WHERE p.expires_at<=clock_timestamp()
   OR authorized(p.contract_id) IS DISTINCT FROM true
   OR (p.archived_at<clock_timestamp()-interval '7 days'
    AND NOT EXISTS (
     SELECT 1 FROM alpha_research_v3.forecasts f WHERE (f.anchor_ref=p.id OR EXISTS (SELECT 1 FROM alpha_research_v3.journal correction WHERE correction.kind='CORRECTION' AND correction.body->>'forecast_id'=f.id::text AND correction.body->>'replacement_payload_ref'=p.id::text))
      AND f.status='RESEARCH_FORECAST'
      AND NOT EXISTS (SELECT 1 FROM alpha_research_v3.outcomes o
       JOIN alpha_research_v3.journal j ON j.id=o.id
       WHERE o.forecast_id=f.id AND o.status='MATURED'
       AND NOT EXISTS (SELECT 1 FROM alpha_research_v3.outcomes newer
        JOIN alpha_research_v3.journal nj ON nj.id=newer.id
        WHERE newer.forecast_id=f.id AND nj.seq>j.seq))))
  ORDER BY archived_at,id LIMIT 128 FOR UPDATE SKIP LOCKED
 ) DELETE FROM payloads p USING selected s WHERE p.id=s.id;
 GET DIAGNOSTICS n=ROW_COUNT;RETURN n;
END $$;
-- Audited compaction changes only encrypted representation, never identity or TTL.
CREATE FUNCTION alpha_research_v3.compaction_candidates(after_id uuid DEFAULT NULL) RETURNS TABLE(id uuid) LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,alpha_research_v3,alpha_licensed_v3,pg_temp AS $$
 SELECT id FROM payloads WHERE expires_at>clock_timestamp() AND authorized(contract_id)
 AND (after_id IS NULL OR id>after_id) ORDER BY id LIMIT 16
$$;
CREATE FUNCTION alpha_research_v3.repack_payload(pid uuid,old_bytes bytea,new_bytes bytea) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,alpha_research_v3,alpha_licensed_v3,pg_temp AS $$
DECLARE n int; BEGIN
 PERFORM pg_advisory_xact_lock(280014);
 UPDATE payloads SET ciphertext=new_bytes,archived_at=coalesce(archived_at,clock_timestamp()) WHERE id=pid AND ciphertext=old_bytes
 AND octet_length(new_bytes)<octet_length(old_bytes)
 AND expires_at>clock_timestamp() AND authorized(contract_id);
 GET DIAGNOSTICS n=ROW_COUNT;RETURN n=1;
END $$;
REVOKE ALL ON FUNCTION alpha_research_v3.compaction_candidates(uuid),alpha_research_v3.repack_payload(uuid,bytea,bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION alpha_research_v3.compaction_candidates(uuid),alpha_research_v3.repack_payload(uuid,bytea,bytea) TO alpha_shadow_writer;
COMMIT;
