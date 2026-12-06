-- 6 Dec: three changes asked for before the demo.
--   1. The researcher role is retired. Everyone who had it becomes an analyst (analysts could already do
--      everything researchers could, and also review findings).
--   2. Admins can delete a project. Deleting hides it from everyone; its data and audit trail stay, because
--      evidence and audit records are append-only by design.
--   3. Two-step verification can use a 6-digit code sent by email instead of an authenticator app.
--      The API sends and checks the code, then records the sign-in session as verified. Every place that
--      required "aal2" (RLS, RPCs) goes through app.is_aal2(), so accepting a verified session there is enough.

-- ------------------------------------------------------------------ 1. researcher -> analyst
UPDATE public.memberships SET role = 'analyst' WHERE role = 'researcher';
ALTER TABLE public.memberships DROP CONSTRAINT IF EXISTS memberships_role_check;
ALTER TABLE public.memberships ADD CONSTRAINT memberships_role_check
  CHECK (role IN ('admin', 'analyst', 'viewer', 'coordinator', 'field_agent'));

-- ------------------------------------------------------------------ 2. delete (hide) a project
ALTER TABLE public.projects
  ADD COLUMN deleted_at timestamptz,
  ADD COLUMN deleted_by uuid REFERENCES auth.users (id);

DROP POLICY IF EXISTS projects_member_read ON public.projects;
CREATE POLICY projects_member_read ON public.projects FOR SELECT TO authenticated
  USING (deleted_at IS NULL AND app.is_member(org_id));
DROP POLICY IF EXISTS projects_admin_update ON public.projects;
CREATE POLICY projects_admin_update ON public.projects FOR UPDATE TO authenticated
  USING (deleted_at IS NULL AND app.has_role(org_id, ARRAY['admin']))
  WITH CHECK (deleted_at IS NULL AND app.has_role(org_id, ARRAY['admin']));

-- Admin only. The caller types the project name to confirm. Audited by the projects audit trigger.
CREATE OR REPLACE FUNCTION public.delete_project(p_project uuid, p_confirm_name text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
DECLARE v_org uuid; v_name text;
BEGIN
  SELECT org_id, election_name INTO v_org, v_name FROM public.projects WHERE id = p_project AND deleted_at IS NULL;
  IF v_org IS NULL THEN
    RAISE EXCEPTION 'not_found: project' USING ERRCODE = 'no_data_found';
  END IF;
  PERFORM app.require_admin(v_org);
  IF btrim(coalesce(p_confirm_name, '')) <> btrim(v_name) THEN
    RAISE EXCEPTION 'confirm_mismatch: type the project name exactly to delete it' USING ERRCODE = 'check_violation';
  END IF;
  UPDATE public.projects SET deleted_at = now(), deleted_by = auth.uid() WHERE id = p_project;
END $$;
REVOKE ALL ON FUNCTION public.delete_project(uuid, text) FROM PUBLIC, anon;
GRANT EXECUTE ON FUNCTION public.delete_project(uuid, text) TO authenticated;

-- ------------------------------------------------------------------ 3. two-step by email code
-- Codes are stored as HMAC hashes only. Neither table is reachable through the Data API.
CREATE TABLE app.two_step_codes (
  id          uuid NOT NULL DEFAULT gen_random_uuid() PRIMARY KEY,
  user_id     uuid NOT NULL REFERENCES auth.users (id) ON DELETE CASCADE,
  session_id  uuid NOT NULL,
  code_hash   text NOT NULL,
  attempts    integer NOT NULL DEFAULT 0,
  created_at  timestamptz NOT NULL DEFAULT now(),
  expires_at  timestamptz NOT NULL,
  used_at     timestamptz
);
CREATE INDEX two_step_codes_session_idx ON app.two_step_codes (session_id, created_at DESC);
CREATE INDEX two_step_codes_user_idx ON app.two_step_codes (user_id, created_at DESC);

CREATE TABLE app.two_step_sessions (
  session_id  uuid NOT NULL PRIMARY KEY,
  user_id     uuid NOT NULL REFERENCES auth.users (id) ON DELETE CASCADE,
  verified_at timestamptz NOT NULL DEFAULT now(),
  expires_at  timestamptz NOT NULL
);
REVOKE ALL ON app.two_step_codes, app.two_step_sessions FROM PUBLIC, anon, authenticated;
GRANT ALL ON app.two_step_codes, app.two_step_sessions TO service_role;

-- Verified if the token says aal2 (authenticator app), or this sign-in session passed an email code.
CREATE OR REPLACE FUNCTION app.is_aal2() RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = '' AS $$
  SELECT coalesce(auth.jwt() ->> 'aal', '') = 'aal2'
      OR EXISTS (
           SELECT 1 FROM app.two_step_sessions s
            WHERE s.session_id::text = auth.jwt() ->> 'session_id'
              AND s.user_id = auth.uid()
              AND s.expires_at > now())
$$;
REVOKE ALL ON FUNCTION app.is_aal2() FROM PUBLIC, anon;
GRANT EXECUTE ON FUNCTION app.is_aal2() TO authenticated, service_role;

-- Evaluate the check once per query, not once per row (it now reads a table).
DO $$
DECLARE p record;
BEGIN
  FOR p IN SELECT tablename, policyname, cmd FROM pg_policies
            WHERE schemaname = 'public' AND policyname LIKE '%\_require\_mfa' LOOP
    IF p.cmd IN ('SELECT', 'DELETE') THEN
      EXECUTE format('ALTER POLICY %I ON public.%I USING ((SELECT app.is_aal2()))', p.policyname, p.tablename);
    ELSIF p.cmd = 'INSERT' THEN
      EXECUTE format('ALTER POLICY %I ON public.%I WITH CHECK ((SELECT app.is_aal2()))', p.policyname, p.tablename);
    ELSE
      EXECUTE format('ALTER POLICY %I ON public.%I USING ((SELECT app.is_aal2())) WITH CHECK ((SELECT app.is_aal2()))',
                     p.policyname, p.tablename);
    END IF;
  END LOOP;
END $$;

-- ------------------------------------------------------------------ 4. result sheets come from field agents
-- Only field agents upload sheet photos (enforced in the API). Admins and the area's coordinators are told.
ALTER TABLE public.notifications DROP CONSTRAINT IF EXISTS notifications_kind_check;
ALTER TABLE public.notifications ADD CONSTRAINT notifications_kind_check
  CHECK (kind IN ('escalation_raised', 'escalation_sent_up', 'escalation_resolved', 'incident', 'sheet_uploaded'));
