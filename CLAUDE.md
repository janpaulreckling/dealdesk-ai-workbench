Lies die CLAUDE.md und setze Meilenstein 1 als vollständigen Vertical Slice um:

1. Struktur, Git-Hygiene & Konfiguration:
   - Erstelle die Ordnerstruktur (/config, /data, /data/deal_documents, /src, /evals, /output, /reports, /docs, /tests), `.env.example` (ohne Keys) und eine saubere `.gitignore` (`.env`, `*.db`, `output/*` strikt ausgeschlossen).
   - Implementiere `config/commercial_rules.json`, `config/approval_matrix.json` (unabhängige Auslöser, höchste Finanzstufe gewinnt + unabhängige Legal-Prüfung, Rollen: `SYSTEM_AUTO_APPROVE`, `AE`, `Deal Desk Analyst`, `VP Finance`, `CFO / Executive Approver`, `Legal Counsel`), `config/negotiation_levers.json` und `data/commercial_playbooks.md` (§1.1–§4.3 mit Versionsnummer).

2. Signature-Demo-Datensatz („The 15% Discount That Was Really 36.25%“) & Stammdaten:
   - Erstelle `data/org_directory.json`, `data/pricing_catalog.json` und `data/crm_accounts.csv`.
   - Erstelle den synthetischen Signature-Demo-Deal (`DEAL-2026-001`, 12 Monate, $240,000 List Value, 15 % Headline Discount im CRM, 3 kostenlose Monate *innerhalb* der 12-Monats-Laufzeit in `data/deal_documents/DEAL-2026-001_order_form.txt`, 10 % Partner Commission in `data/deal_documents/DEAL-2026-001_partner_agreement.txt`, $42,000 direkte Delivery-Kosten -> $204,000 / $153,000 / 36,25 % / $15,300 / $95,700 / ~62,55 % `Deal Contribution Margin`).
   - Ergänze weitere Test-Deals für Grenzwerte (System Auto-Approve, Analyst, VP Finance, Legal-Klausel, Ramp-Deal, fehlende Pflichtangaben).

3. Kern-Engine, Extraktion, Transaktionales Audit & Verifizierter CRM-Sync:
   - `src/term_reconciliation.py`: Dokumenten-Extraktion mit Verbatim-Excerpt-Prüfung (`--mock` + konfigurierbarer Live-LLM-Provider-Adapter, niemals stiller Fallback auf Mock bei Live-Fehlern).
   - `src/concession_engine.py` & `src/commercial_engine.py`: Deterministische `Decimal`-Wasserfallberechnung (Layer A–F), Approval-Routing (inkl. separatem Legal-Track), vollständiger `deal_version_hash` und Re-Approval-Invalidierung.
   - `src/rbac.py`, `src/audit_log.py` & `src/crm_sync.py`: SQLite-Transaktionen für Zustand & SHA-256-Audit-Kette + JSONL-Export + Checkpoint-Export (inkl. dokumentierter Grenzen ohne externen Speicher), Segregation-of-Duties-Prüfung (kein Self-Approval) und idempotenter CRM-Sandbox-Sync inklusive Retry nach simuliertem Fehler und Read-Back-Verifikation.

4. End-to-End-Abnahme & Pflicht-Tests:
   - Implementiere `src/run_demo_flow.py` (`--mock` und `--live`), der die Signature-Demo komplett von Intake bis CRM-Sync durchläuft—inklusive nachträglicher Änderung eines materiellen Terms nach Freigabe, erneuter Genehmigung, simuliertem Sync-Fehler mit Duplikat-freiem Retry und Read-Back-Check.
   - Schreibe und starte die `pytest`-Suite für alle Rechen-, Matrix-, RBAC-, Re-Approval-, Audit- und Sync-Anforderungen aus Abschnitt 4F, schlage am Ende eine präzise Commit-Message vor und gib deine 3-Satz-Zusammenfassung auf Englisch.
