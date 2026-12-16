# Educational Model

This document explains the learning design behind VITAL.

## Educational purpose

VITAL is not just a chatbot attached to a lecture video. It is a study companion designed to help learners:

- understand recorded lecture content,
- revisit difficult material,
- connect the lecture to supporting readings,
- ask questions at the point of confusion,
- review earlier material when studying later lectures.

The underlying goal is to make lecture-based learning more active, reflective, and responsive.

## Learner-centered design

The tutoring engine in `src/vital/tutor/engine.py` is intentionally grounded in learner-centered teaching principles.

It aims to:

- respect the learner as capable and self-directed,
- respond in a clear and humane tone,
- provide scaffolded help rather than immediate over-helping,
- be explicit about uncertainty,
- keep the conversation relevant to the course.

This is important because many educational chat systems either behave like generic search tools or become overly rigid scripted tutors. VITAL is designed to be more flexible and pedagogically useful than either extreme.

## How a tutoring turn flows

Every student message passes through the same steps. The model makes the
pedagogical judgments; the code decides which moves are on the table and
keeps count.

```mermaid
flowchart TD
    A["Student pauses the video<br/>and asks a question"] --> B{"Paused inside an<br/>in-video quiz window?"}
    B -- yes --> L["Quiz lockout: the chat declines,<br/>and the attempt is logged"]
    B -- no --> D["Code sets the allowed moves:<br/>is withholding budget left?<br/>was the last move a deflection?"]
    D --> E["Model reads the learner, then picks<br/>one allowed move and writes the reply"]
    E -. "needs evidence" .-> S[("Search course content<br/>(at most 2 rounds)")]
    S -.-> E
    E --> F{"Learner asked to be told,<br/>but the move withholds?"}
    F -- yes --> G["Ask once more with<br/>only answering moves allowed"]
    F -- no --> H
    G --> H["Update the budget:<br/>withholding spends it,<br/>answering resets it"]
    H --> I["Reply shown; turn logged<br/>for instructor insights"]
```

## The tutoring moves

The policy engine uses a finite set of response modes. These are not random styles; they are pedagogical actions.

### Socratic probe
Used when the learner should generate their own reasoning.

Educational purpose:
- activate prior knowledge,
- encourage explanation,
- diagnose understanding.

### Hint
Used when the learner is close to the answer but needs scaffolding.

Educational purpose:
- reduce frustration,
- preserve learner agency,
- guide reasoning without giving away too much.

### Prompt
Used when the learner needs a very structured partial step.

Educational purpose:
- support completion,
- lower cognitive load,
- keep the learner participating.

### Explanation
Used when a direct explanation is appropriate.

Educational purpose:
- clarify difficult material,
- consolidate understanding,
- provide a grounded response.

### Feedback
Used when the learner has attempted an answer.

Educational purpose:
- affirm what is useful,
- identify a misconception,
- suggest a productive next step.

### Direct answer
Used for straightforward information requests.

Educational purpose:
- respect direct questions,
- avoid unnecessary probing,
- keep the system useful and responsive.

### Redirect
Used when the learner asks something outside lecture scope.

Educational purpose:
- preserve course relevance,
- acknowledge the question respectfully,
- bridge it back to the lecture when possible.

### Future content notice
Used when the learner asks about material that appears later in the course.

Educational purpose:
- avoid teaching out of sequence too aggressively,
- orient the learner,
- offer a preview without overloading the current lesson.

## The withholding budget

Scaffolded help is only pedagogically useful if it ends. A tutor that keeps
asking questions past the point of productivity stops being Socratic and starts
being evasive, and a learner who has said "I don't know" has already told you
the probing is done.

So the engine bounds it. `TUTOR_MAX_NUDGES` (default 2) is the number of
consecutive withholding moves the tutor may play before it must answer.
Socratic probe, hint, prompt, redirect, and future content notice all spend
the budget; explanation, feedback, and direct answer reset it.

The tutor therefore moves through three states. The diagram shows the
default budget of 2:

```mermaid
stateDiagram-v2
    direction LR
    state "Budget open<br/>0 of 2 used<br/>all 8 moves allowed" as Open
    state "One nudge in<br/>1 of 2 used<br/>all 8 moves allowed" as One
    state "Budget spent<br/>2 of 2 used<br/>answering moves, plus a<br/>deflection when needed" as Spent

    [*] --> Open
    Open --> One : withholding or deflecting move
    One --> Spent : withholding or deflecting move
    Spent --> Spent : redirect or future notice
    Open --> Open : answering move
    One --> Open : answering move
    Spent --> Open : answering move
```

| Move group | Moves | Effect on the budget |
|---|---|---|
| **Withholding** | socratic probe, hint, prompt | Spends one step; unavailable once the budget is spent |
| **Deflecting** | redirect, future content notice | Spends one step; never twice in a row; still available when spent, so an off-topic question or a pasted quiz item can always be declined |
| **Answering** | explanation, feedback, direct answer | Resets the budget to 0 |

Two rules cut across every state: a learner who asks to be told gets an
answering move on that turn, whatever the budget says, and a deflection
cannot immediately repeat itself.

Two details make this a mechanism rather than an aspiration:

- The budget is enforced by **narrowing the response schema**, not by asking
  the model to restrain itself. Once it is spent, another nudge is not
  expressible. A cap stated only in the prompt, as a preference, is one the
  model routinely ignores.
- The engine reads the learner before choosing a move (`learner_state`:
  attempting, stuck, asking for answer, off topic). An explicit request to be
  told produces an answer on that turn regardless of how much budget is left.

A deflection also cannot immediately repeat itself, so a question cannot be
bounced back twice in a row.

`learner_state` is logged per turn in `chat_turns`, so the instructor insights
page can show how often students are attempting versus stuck versus asking to
be told.

## Why pause-time chat matters

The front end disables chat while the video is playing.
This is not merely a UI choice; it is an instructional decision.

It encourages a pattern of:

**watch → pause → think → ask → continue**

That pattern aligns well with how learners actually use recorded lectures when studying:

- they replay confusing moments,
- they pause to reflect,
- they ask focused questions,
- they return to the recording with a clearer goal.

## Retrieval as a learning support

The retrieval layer is not only a technical search mechanism. It also shapes the learning experience.

Because the system stores metadata for:

- module order,
- lecture order,
- transcript timing,
- document provenance,

it can support questions like:

- “What did we cover earlier?”
- “Is this discussed later in the course?”
- “How does this lecture relate to the previous one?”
- “Which uploaded reading explains this more fully?”

That makes the system especially useful for review and synthesis.

## Cross-lecture learning

A valuable feature of the retrieval logic is that it can surface material from earlier lectures.

This means a student on Lecture 2 can still ask for a quick review of Lecture 1, provided the earlier material is relevant to the query.

That is educationally useful because real learning is cumulative. Students often need to revisit prior material to understand later content.

## Support for supplemental materials

The admin dashboard supports uploading PDF, DOCX, and text documents into the same knowledge base as lecture transcripts.

This allows the system to act more like a course learning environment than a lecture-only assistant.

Possible use cases include:

- assigned readings,
- lecture outlines,
- study guides,
- policy documents,
- course handouts,
- clinical or professional reference sheets.

## Strengths of the design

From an educational standpoint, the project has several strong features:

- it keeps learners in the course context,
- it supports active review of lecture material,
- it can connect lecture and reading materials,
- it supports both direct answers and scaffolded dialogue,
- it allows the system to say when it does not know.

## Limitations and tradeoffs

The project is a prototype, so it makes some pragmatic tradeoffs:

- the quality of responses depends on the quality of transcripts and uploaded materials,
- retrieval is only as strong as the available embeddings and metadata,
- the policy engine still depends on LLM behavior,
- it is not a substitute for instructor feedback or assessment,
- it does not replace the teaching team when content or policy questions are outside the available materials.

These are acceptable tradeoffs for a course companion system, as long as users understand the boundaries.

## Teaching use cases

VITAL is well suited for:

- reviewing recorded lectures,
- exam preparation,
- post-lecture clarification,
- connected reading support,
- professional education,
- course-based tutoring experiments.

## Bottom line

The educational ambition of VITAL is to help learners move from passive exposure to active understanding.

It does this by combining lecture playback, course-specific retrieval, and a tutoring policy that tries to support thoughtful, honest, and context-sensitive dialogue.

