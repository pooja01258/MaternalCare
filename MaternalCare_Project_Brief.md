# MaternalCare --- Project Brief

**Project type:** Staff-facing maternal healthcare tracking and
follow-up prototype\
**Current technology:** Python, Flask, SQLite, HTML\
**Intended context:** Hackathon prototype; not a deployed healthcare
service\
**Last updated:** 5 December 2026

------------------------------------------------------------------------

## 1. Project overview

MaternalCare is a proposed digital system to help authorized healthcare
staff maintain antenatal checkup records and coordinate follow-up when a
pregnant woman misses a scheduled checkup.

The system is intended primarily for healthcare workers and
administrators---not as a self-service pregnancy app for patients.

The idea is based on a local problem described by the project team:
antenatal records are maintained in paper books, and staff can have
difficulty finding a woman's previous checkup history when she visits
another hospital or identifying women who have missed a scheduled
checkup.

## 2. Problem statement

Paper-based records can make it difficult for health workers to:

-   Find a woman's checkup history quickly.
-   Access relevant history when she attends a different participating
    hospital.
-   Identify missed or overdue checkups.
-   Coordinate follow-up between healthcare staff and ASHA workers.
-   Track whether a follow-up case has been resolved.

MaternalCare aims to demonstrate how a centralized, access-controlled
record and follow-up workflow could help address these coordination
problems.

## 3. Intended users

  -----------------------------------------------------------------------
  User                                Intended responsibilities
  ----------------------------------- -----------------------------------
  Hospital / healthcare staff         Register a pregnancy record, enter
                                      checkups, view history, receive
                                      overdue alerts

  ASHA worker / ANM                   View assigned follow-up cases,
                                      contact or visit the woman, record
                                      follow-up outcomes

  Government authority / supervisor   Monitor unresolved overdue cases
                                      and review area-level follow-up
                                      activity
  -----------------------------------------------------------------------

**Still to implement:** User accounts, role permissions, worker
assignments, and authority-level access.

## 4. Proposed workflow

1.  Authorized staff register a pregnancy record and receive a unique
    registration ID.
2.  Staff enter antenatal checkup details and the next due date based on
    the applicable care plan.
3.  The system displays the patient's checkup history.
4.  When a recorded due date passes without a subsequent checkup, the
    case is identified as overdue.
5.  The assigned ASHA worker and healthcare staff are notified.
6.  The ASHA worker records follow-up attempts and outcomes.
7.  If the case remains unresolved for 14 days after it is marked
    overdue, the government authority is notified.
8.  Once a verified checkup is completed and recorded, the case is
    marked resolved and further escalation stops.

### Escalation rules agreed for the prototype

-   **First alert:** Notify both the assigned ASHA worker and healthcare
    staff when a checkup becomes overdue.
-   **Follow-up window:** 14 days (two weeks), counted from the date the
    case is marked overdue.
-   **Escalation:** If still unresolved after those 14 days, notify the
    government authority.
-   **Resolution:** A verified completed checkup resolves the case and
    stops further escalation.

The 14-day clock should be based on a stored `overdue_since` date,
rather than simply adding 14 days to the checkup due date. This
preserves the agreed rule that the period starts when the case is marked
overdue.

## 5. Planned features

### Core records

-   Register a pregnancy record using a unique registration ID.
-   Store basic demographic/contact details needed for the prototype.
-   Enter checkup date, blood pressure, weight, notes, and next due
    date.
-   View a patient's checkup history.

### Follow-up

-   Record follow-up date, status, and remarks.
-   Show overdue cases on a dashboard.
-   Display the last checkup date and next due date.
-   Notify the assigned ASHA worker and healthcare staff in the
    prototype.
-   Escalate unresolved cases to an authority after 14 days.
-   Stop escalation after a verified completed checkup.

### Administration (planned)

-   Separate staff, ASHA/ANM, and authority views.
-   Assign cases to workers.
-   Provide an authority dashboard for unresolved cases and follow-up
    monitoring.
-   Add audit history for important record changes.

### Identity verification (idea; not implemented)

A camera-based verification feature has been discussed to reduce
fraudulent checkup entries. A camera capture by itself does not verify
identity. Any real face-matching or liveness system would require a
properly assessed implementation, consent, security controls, and a
manual alternative. A failed camera check must never prevent someone
from receiving healthcare.

## 6. Current implementation status

The project has been started locally in VS Code using Flask and SQLite.

### Implemented / previously tested

-   Flask application and local development server.
-   SQLite database and patient registration table.
-   Patient registration form and patient listing.
-   Checkup entry form.
-   Checkup history lookup by registration ID.
-   Follow-up entry form and storage.
-   Follow-up dashboard showing patient checkup and follow-up
    information.
-   A `next_checkup_date` field was added to the checkup form and
    database.
-   Basic overdue-date comparison was added to the dashboard route.
-   An overdue section was added to the dashboard HTML.

### Current troubleshooting issue

The dashboard continued to show **"Not scheduled"** for the next checkup
due date, even after another checkup was submitted.

The team inspected: - The `add_checkup()` route, which reads
`next_checkup_date` and includes it in the checkup INSERT. - The checkup
HTML form, where the due-date field was moved above the submit button. -
The checkup history template, where a due-date column was added. - The
database table definition in `database.py`, where `next_checkup_date`
was added to the `checkups` table definition.

The issue was not yet confirmed as fixed. The next diagnostic step
proposed was to read the existing SQLite records directly and inspect
the stored values:

``` bash
python -c "import sqlite3; c=sqlite3.connect('maternal_healthcare.db'); print(c.execute('SELECT registration_id, checkup_date, next_checkup_date FROM checkups').fetchall()); c.close()"
```

This command only reads the database. It does not update or delete
records.

**Important:** The existing database had already received an
`ALTER TABLE` adding `next_checkup_date`. Do not run the same
`ALTER TABLE` again; SQLite will report that the column already exists.
Updating the `CREATE TABLE` definition in `database.py` helps future
database creation but does not itself repair or rewrite the existing
database.

### Existing database tables

-   `patients`
-   `checkups`
-   `followups`

The project has experienced earlier setup/debugging issues, including a
missing table and an SQLite database lock, but those were resolved
during development. Preserve the current database and its records.

## 7. Remaining development plan

Suggested order:

1.  **Resolve due-date storage and display**
    -   Inspect the direct SQLite query output.
    -   Confirm the due date is stored for the intended registration ID.
    -   Confirm the checkup history query and dashboard query return the
        expected columns.
2.  **Make overdue detection reliable**
    -   Identify the latest checkup for each pregnancy.
    -   Mark a case overdue only when its due date has passed and no
        later checkup has been recorded.
    -   Persist the date it was first marked overdue.
3.  **Build in-app alerts**
    -   Show alerts for the assigned ASHA worker and healthcare staff.
    -   Do not claim SMS, email, or push alerts are sent unless an
        external service is actually integrated.
4.  **Implement follow-up task tracking**
    -   Store assignment, follow-up attempts, status, and remarks.
5.  **Implement 14-day escalation**
    -   Escalate unresolved cases after 14 days from `overdue_since`.
    -   Stop escalation when a verified checkup resolves the case.
6.  **Add roles and permissions**
    -   Staff, ASHA/ANM, and authority accounts.
    -   Restrict access according to role and assignment.
7.  **Build the authority dashboard**
    -   Show unresolved cases and escalation status.
8.  **Improve the homepage navigation**
    -   Link registration, patient list, checkup entry, checkup history,
        follow-up entry, follow-up dashboard, notifications, and
        authority dashboard when those pages exist.
9.  **Prepare a stable hackathon demo**
    -   Use fictional sample data only.
    -   Test the full workflow from registration through
        resolution/escalation.
    -   Prepare a short explanation of the problem, workflow, and
        limitations.

## 8. Suggested hackathon demonstration

A concise demonstration could use one fictional patient record:

1.  Register a fictional patient.
2.  Enter a checkup and a next due date.
3.  Show the checkup history.
4.  Demonstrate an overdue case using a controlled test date or clearly
    labelled demo data.
5.  Show the in-app alert for healthcare staff and the assigned ASHA
    worker.
6.  Record a follow-up attempt.
7.  Demonstrate the 14-day escalation state.
8.  Record a verified subsequent checkup and show that the case is
    resolved.

Do not alter real patient records to create a demo. Use a separate test
database or clearly fictional records.

## 9. Privacy, safety, and deployment limitations

MaternalCare is currently an educational/hackathon prototype. It is not
ready for real patient data or clinical use.

Before any real deployment, the project would need, at minimum:

-   Formal approval and coordination with the relevant health
    authorities.
-   A clear lawful basis and privacy notice for collecting and sharing
    personal data.
-   Strong authentication and role-based authorization.
-   Encryption in transit and at rest.
-   Audit logs for viewing and changing sensitive records.
-   Secure backups, retention rules, and incident response.
-   Tested access controls across participating facilities.
-   Clinical review of the checkup schedule and escalation workflow.
-   A reliable process for correcting inaccurate records.
-   Human oversight and a way to continue care if the application is
    unavailable.

Do not require Aadhaar as the default unique identifier for this
prototype. Use a project-generated registration ID. Do not use real
patient names, phone numbers, addresses, or medical information in a
public repository or demo.

Checkup schedules must follow approved antenatal-care guidance and the
individual's care plan. Do not assume every patient has the same monthly
schedule.

## 10. Collaboration with a friend

The project can be developed on two laptops using a shared GitHub
repository.

Suggested collaboration practices: - Keep `app.py`, `database.py`, and
the `templates/` directory in the repository. - Use separate branches
for separate features. - Agree who is editing each file to reduce merge
conflicts. - Commit small, working changes with clear messages. - Do not
upload real patient data, secrets, passwords, or a live production
database. - Share setup instructions and use fictional seed data so both
laptops can run the prototype.

A simple `requirements.txt` should list the Python dependencies,
including Flask. Each collaborator should create their own local virtual
environment and local SQLite test database.

## 11. Hack With Hyderabad 4.0 --- items to confirm

The conversation identified a Devnovate event listing for **Hack With
Hyderabad 4.0**, with a stated event date of 18 December 2026 and a
stated registration deadline of 12 December 2026. These details should
be reconfirmed on the organiser's current official page.

An online prototype screening / shortlisting requirement was mentioned
by a friend, but it was not confirmed from the event listing during the
conversation.

Ask the organisers: - Is online prototype submission required before the
offline event? - Is there a screening or shortlisting round? - Must a
prototype be fully working at the time of registration? - What exactly
must be submitted, and in what format? - When will shortlisted teams be
informed? - Can a team register before the prototype is complete? - What
are the team-size and attendance requirements?

Do not assume registration guarantees a place in the offline event until
the organiser confirms the selection process.

------------------------------------------------------------------------

## 12. One-paragraph project pitch

**MaternalCare is a staff-facing maternal healthcare follow-up prototype
designed to help authorized health workers maintain antenatal checkup
records and coordinate follow-up for missed appointments. It provides
pregnancy registration, checkup history, overdue-case identification,
ASHA and healthcare-staff follow-up, and a planned 14-day escalation
process for unresolved cases. The prototype is being developed with
Flask and SQLite, with a focus on improving record continuity and
coordination while recognizing that real deployment requires
health-authority approval, privacy safeguards, security, and clinical
validation.**
