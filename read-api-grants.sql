-- Run as the shop owner after migration with psql -v backend_role=...
-- Use a dedicated ordinary login with no inherited application write grants.
\set ON_ERROR_STOP on
SELECT current_database() AS shop_database \gset
BEGIN;
REVOKE CREATE, TEMPORARY ON DATABASE :"shop_database" FROM :"backend_role";
REVOKE CREATE ON SCHEMA public FROM :"backend_role";
GRANT CONNECT ON DATABASE :"shop_database" TO :"backend_role";
GRANT USAGE ON SCHEMA public TO :"backend_role";
GRANT SELECT ON public.alembic_version, public.settings, public.plans, public.groups TO :"backend_role";
GRANT SELECT ON public.messages TO :"backend_role";
GRANT SELECT, INSERT, UPDATE ON public.purchases TO :"backend_role";
GRANT USAGE ON SEQUENCE public.purchases_id_seq TO :"backend_role";
GRANT SELECT, INSERT, UPDATE, DELETE ON public.upi_accounts, public.proof_images TO :"backend_role";
GRANT USAGE ON SEQUENCE public.upi_accounts_id_seq, public.proof_images_id_seq TO :"backend_role";
GRANT SELECT, INSERT ON public.admin_messages TO :"backend_role";
GRANT USAGE ON SEQUENCE public.admin_messages_id_seq TO :"backend_role";
GRANT SELECT, INSERT, UPDATE ON public.payment_approval_attempts TO :"backend_role";
GRANT INSERT, UPDATE ON public.messages TO :"backend_role";
GRANT UPDATE (welcome_message, short_info, onboarding_complete, onboarding_step, upi_id, upi_qr_path, ticket_auto_close_days)
    ON public.settings TO :"backend_role";
GRANT INSERT, UPDATE, DELETE ON public.plans, public.groups TO :"backend_role";
GRANT USAGE ON SEQUENCE public.plans_id_seq, public.groups_id_seq TO :"backend_role";
GRANT SELECT, INSERT, UPDATE, DELETE ON public.staff TO :"backend_role";
GRANT USAGE ON SEQUENCE public.staff_id_seq TO :"backend_role";
GRANT SELECT, INSERT, UPDATE ON public.users, public.tickets, public.ticket_messages,
    public.support_delivery_jobs TO :"backend_role";
GRANT SELECT, INSERT, UPDATE, DELETE ON public.support_categories, public.ticket_drafts TO :"backend_role";
GRANT SELECT, INSERT ON public.ticket_notifications TO :"backend_role";
GRANT USAGE ON SEQUENCE public.support_categories_id_seq, public.tickets_id_seq,
    public.ticket_messages_id_seq, public.ticket_notifications_id_seq, public.support_delivery_jobs_id_seq
    TO :"backend_role";
REVOKE ALL ON public.support_delivery_jobs FROM PUBLIC;
REVOKE ALL ON SEQUENCE public.support_delivery_jobs_id_seq FROM PUBLIC;
COMMIT;
