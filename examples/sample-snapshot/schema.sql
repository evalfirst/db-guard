-- db-guard schema snapshot (DDL only, no rows)
-- Synthetic example schema. No real system is described here.

CREATE TABLE public.orgs (
    id uuid NOT NULL,
    slug text NOT NULL,
    name text NOT NULL,
    created_at timestamp with time zone NOT NULL
);
ALTER TABLE ONLY public.orgs ADD CONSTRAINT orgs_pkey PRIMARY KEY (id);
CREATE UNIQUE INDEX orgs_slug_key ON public.orgs USING btree (slug);

CREATE TABLE public.users (
    id bigint NOT NULL,
    org_id uuid NOT NULL,
    email text NOT NULL,
    last_event_id bigint,
    created_at timestamp with time zone NOT NULL
);
ALTER TABLE ONLY public.users ADD CONSTRAINT users_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.users ADD CONSTRAINT users_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.orgs(id);
CREATE INDEX users_org_id_idx ON public.users USING btree (org_id);
CREATE INDEX users_created_at_idx ON public.users USING btree (created_at);

CREATE TABLE public.kinds (
    kind text NOT NULL,
    label text NOT NULL
);
ALTER TABLE ONLY public.kinds ADD CONSTRAINT kinds_pkey PRIMARY KEY (kind);

CREATE TABLE public.events (
    id bigint NOT NULL,
    org_id uuid NOT NULL,
    org_slug text NOT NULL,
    kind text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    payload jsonb
);
ALTER TABLE ONLY public.events ADD CONSTRAINT events_pkey PRIMARY KEY (id);
CREATE INDEX events_org_slug_idx ON public.events USING btree (org_slug);
CREATE INDEX events_ts_idx ON public.events USING btree (created_at DESC);
ALTER TABLE public.events ENABLE ROW LEVEL SECURITY;
CREATE POLICY events_tenant_isolation ON public.events
    USING ((org_id = (current_setting('app.org_id'::text))::uuid));

-- Hourly rollup of events (stands in for a continuous aggregate / materialized view).
CREATE TABLE public.events_hourly (
    bucket timestamp with time zone NOT NULL,
    org_id uuid NOT NULL,
    kind text NOT NULL,
    event_count bigint NOT NULL
);
CREATE UNIQUE INDEX events_hourly_org_bucket_kind_idx ON public.events_hourly USING btree (org_id, bucket DESC, kind);
CREATE INDEX events_hourly_bucket_idx ON public.events_hourly USING btree (bucket DESC);
