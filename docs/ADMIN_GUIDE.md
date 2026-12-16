# VITAL — Admin Guide
### How to Add and Manage Course Content

> **Who this guide is for:** Course instructors and course coordinators who need to add lecture videos and reading materials to the VITAL platform. No technical background is required.

---

## Table of Contents

1. [What is the Admin Dashboard?](#1-what-is-the-admin-dashboard)
2. [How to Access It](#2-how-to-access-it)
3. [Getting a Panopto Video Link](#3-getting-a-panopto-video-link)
4. [Getting a Transcript from Panopto](#4-getting-a-transcript-from-panopto)
5. [Adding a Lecture Video](#5-adding-a-lecture-video)
6. [Organising Videos into Modules](#6-organising-videos-into-modules)
7. [Adding a Supplementary Document](#7-adding-a-supplementary-document)
8. [Removing a Video or Document](#8-removing-a-video-or-document)
9. [What Students Will See](#9-what-students-will-see)
10. [Troubleshooting](#10-troubleshooting)

---

## 1. What is the Admin Dashboard?

The Admin Dashboard is the back-end control panel for VITAL. From here you can:

- **Add lecture videos** — paste in the Panopto link and upload the transcript so the AI chatbot can answer students' questions about the lecture.
- **Add reading materials** — upload PDFs, Word documents, or text files (e.g., journal articles, course notes) so the chatbot can also answer questions about those.
- **Remove outdated content** — delete videos or documents that are no longer relevant to the course.

Everything you add here immediately becomes available to students on the Student Dashboard inside Canvas.

---

## 2. How to Access It

The Admin Dashboard is accessed by navigating **directly** to the VITAL application URL in your browser — **not** through Canvas.

```
https://<your-vital-server>/admin/
```

> **Note:** When students open VITAL through Canvas, they are taken directly to the Student Dashboard and will never see the Admin section. The admin area is only accessible via direct URL and requires an admin sign-in (the admin password your technical administrator set up, or your institution's sign-in if the server is configured for it).

Once you arrive, you will see the **📚 VITAL Admin Dashboard** with two sections:
- **Lecture Videos** — all videos currently loaded into the system
- **Supplementary Materials** — all documents currently loaded into the system

---

## 3. Getting a Panopto Video Link and Captions

Before adding a video to VITAL, you need two things from Panopto: the **viewer URL** and the **transcript file**. Here is how to get the URL.

1. Open the lecture in Panopto.
2. Click the **Settings wheel cog** next to the video in your library (not inside the viewer).
3. On the OVerview page copy the link under the field **"Viewer Link"**. This is the same URL you will paste into VITAL.
3. Look for an option called **"Captions"**.
4. Download the transcript as a **.txt** file (preferred), **.srt** file, or **.vtt** file.

> **Tip:** Panopto generates automatic captions for most recordings. If captions are not yet available, you may need to wait a few hours after the recording is uploaded, or request that captions be generated from your institution's media team.

### If you have a plain text transcript

If you have typed notes or a Word document with the lecture content, you can save it as a `.txt` file and upload that instead. The chatbot will use whatever text you provide.

---

## 4. Adding a Lecture Video

Once you have the Panopto URL and the transcript file ready, follow these steps:

1. From the Admin Dashboard, click the **`+ Add Video`** button in the **Lecture Videos** section.

2. Fill in the form:

   | Field | What to enter | Required? |
   |---|---|---|
   | **Lecture Title** | The name of the lecture as students will see it on their dashboard. E.g., *"Week 3 — Behavioural Health Assessment"* | ✅ Yes |
   | **Module Name** | The name of the module or week this lecture belongs to. E.g., *"Module 1: Foundations"*. Used to group lectures together. | Optional |
   | **Module Index** | A number representing the order of this module (0, 1, 2, …). The lower the number, the higher up it appears. | Optional |
   | **Lecture Index** | A number representing the order of this lecture within its module (1, 2, 3, …). | Optional |
   | **Panopto Viewer URL** | The full URL you copied in Step 3 above. | ✅ Yes |
   | **Transcript File** | Click the dashed upload box to choose your `.vtt`, `.srt`, or `.txt` transcript file. | ✅ Yes |

3. Click **`Add Video`**.

4. Wait a moment while VITAL processes the transcript and builds the knowledge index. You will see a green confirmation message such as:
   > ✓ *Video added successfully with 42 snippets!*

   The number of "snippets" tells you how many searchable chunks the AI has extracted from the transcript. A typical one-hour lecture will produce 30–80 snippets.

5. Click **`← Back`** to return to the dashboard. Your new video will now appear in the Lecture Videos table.

---

## 5. Organising Videos into Modules

VITAL groups lectures by **Module Name** on the Student Dashboard. Lectures with the same Module Name appear together under a shared heading.

**Example setup for a 3-module course:**

| Lecture Title | Module Name | Module Index | Lecture Index |
|---|---|---|---|
| Introduction to the Course | Module 0: Introduction | 0 | 1 |
| Foundations of Behavioural Health | Module 1: Foundations | 1 | 1 |
| Assessment Modalities | Module 1: Foundations | 1 | 2 |
| Community Health Frameworks | Module 2: Frameworks | 2 | 1 |

> **Tips:**
> - The **Module Name** must be spelled **exactly the same** for all lectures in a group — including spaces and capitalisation.
> - If you leave the Module Name blank, the lecture will appear under an "Unassigned" group.
> - **Module Index** controls which module appears first (0 = top, 1 = second, etc.).
> - **Lecture Index** controls the order of lectures within a module (1 = first, 2 = second, etc.).

---

## 6. Adding a Supplementary Document

You can add readings, guidelines, journal articles, or any other course materials to VITAL's knowledge base. The chatbot will be able to draw on these when students ask questions.

**Supported file formats:** `.pdf`, `.docx`, `.txt`

1. From the Admin Dashboard, click **`+ Add Document`** in the **Supplementary Materials** section.

2. Fill in the form:

   | Field | What to enter | Required? |
   |---|---|---|
   | **Document Title** | A clear name for the material. E.g., *"Delirium in Older Persons — NEJM 2017"* | ✅ Yes |
   | **Module Name** | Optional. Associates this document with a module so it is contextually relevant to lectures in that module. | Optional |
   | **Document File** | Click the dashed upload box and select your `.pdf`, `.docx`, or `.txt` file. | ✅ Yes |

3. Click **`Add Document`**.

4. Wait for the green confirmation message. Processing time depends on file length — a 20-page PDF typically takes 5–15 seconds.

5. Click **`← Back`** to return to the dashboard. The document will appear in the Supplementary Materials table.

> **Note:** Documents do not appear as clickable items on the Student Dashboard — they are silently loaded into the chatbot's knowledge base. Students cannot see or download the files, but the chatbot will use them when answering questions.

---

## 7. Removing a Video or Document

To remove content from VITAL:

1. Find the item in the **Lecture Videos** or **Supplementary Materials** table on the Admin Dashboard.
2. Click the red **`Delete`** button on the right side of that row.
3. A confirmation box will appear asking: *"Are you sure you want to delete this video/document? This cannot be undone."*
4. Click **OK** to confirm.

The item will be removed from both the Student Dashboard and the chatbot's knowledge base immediately.

> ⚠️ **This action cannot be undone.** If you delete a video by mistake, you will need to add it again from scratch by repeating the steps in Section 5.

---

## 8. What Students Will See

After you add content, students who open VITAL through the Canvas course navigation will see:

- A **Lecture Dashboard** showing all your videos, organised by module.
- Each lecture appears as a clickable card. Clicking a card opens the video player.
- The video player shows the **Panopto video** on the left (two-thirds of the screen) and a **live chat panel** on the right (one-third of the screen).
- The chatbot can answer questions about the lecture they are currently watching, as well as any supplementary documents you have uploaded.

Students cannot see the Admin Dashboard, cannot access other students' chat history, and cannot upload or delete any content.

---

## 10. Troubleshooting

### ❌ "Invalid Panopto viewer URL. Must contain `?id=<uuid>`"
You have pasted a URL that does not have the correct format. Go back to Panopto, open the video in the viewer, and copy the URL directly from your browser's address bar. The URL must contain `?id=` followed by a long code.

### ❌ "Transcript must be .txt, .vtt, or .srt file"
The file you uploaded is not a supported format. Save the transcript as a `.vtt`, `.srt`, or `.txt` file and try again. Word documents (`.docx`) are **not** accepted for transcripts — only for supplementary documents.

### ❌ The video was added but the chatbot says it doesn't know anything about the lecture
This usually means the transcript file was empty or very short. Check the original transcript file on your computer — open it in a text editor and make sure it contains the actual spoken words from the lecture. If it only contains timestamps and no text, Panopto may not have finished generating the captions yet.

### ❌ The page says "Error adding video: Connection error"
The system could not reach the AI service to process the transcript. This is usually a temporary network issue. Wait 30 seconds and try again. If the problem persists, contact your technical administrator.

### ❌ A video shows on the dashboard but clicking it gives an error
Double-check that the Panopto Viewer URL is still valid by pasting it into a new browser tab. If Panopto says the video is unavailable or has been deleted, you will need to remove the entry from VITAL (Section 8) and re-add it with the correct URL (Section 5).

### ❌ I can't access the Admin Dashboard
The Admin Dashboard requires an admin sign-in. If you are being redirected or shown a login error, contact your technical administrator for the admin password or to make sure your account has access.

---

*For technical issues beyond the scope of this guide, please contact the VITAL development team.*

