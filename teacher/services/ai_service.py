"""
AI Question Generator Service

Enterprise Service Layer for generating structured questions.
Uses the configured local Ollama model; prompts stay on this machine.
Falls back to a template engine if Ollama is not running.
"""

import json
import os
import re
import urllib.request
import urllib.error

OLLAMA_BASE_URL = "http://127.0.0.1:11434"
# Use a compact text model for text generation; LLaVA remains dedicated to OMR images.
OLLAMA_MODEL        = "qwen3-no-think:latest"
OLLAMA_MODEL_ALT    = "qwen3:4b"
OLLAMA_VISION_MODEL = "llava:latest"   # OMR image reading


def _ollama_chat(
    prompt: str,
    temperature: float = 0.3,
    model: str = None,
    num_predict: int = 2048,
    num_ctx: int = 2048,
    timeout: int = 45,
) -> str:
    """
    Sends a prompt via Ollama /api/chat endpoint.
    Uses the configured model and strips optional reasoning blocks.
    Falls back to the configured alternative if the primary model returns empty.
    Raises RuntimeError if Ollama is unreachable.
    """
    use_model = model or OLLAMA_MODEL

    def _call(m: str) -> str:
        payload = json.dumps({
            "model": m,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
                "keep_alive": "5m",
            "think": False,
            "format": "json",
            "options": {
                "temperature": temperature,
                "num_ctx": max(512, min(int(num_ctx), 4096)),
                "num_predict": max(128, min(int(num_predict), 1024)),
            },
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{OLLAMA_BASE_URL}/api/chat",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                raw = body.get("message", {}).get("content", "").strip()
                # Strip optional model reasoning blocks.
                raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
                return raw
        except (urllib.error.URLError, TimeoutError) as e:
            raise RuntimeError(f"Ollama unreachable: {e}")

    result = _call(use_model)

    # If primary model returns empty, try the alternative
    if not result and use_model != OLLAMA_MODEL_ALT:
        print(f"[AI Service] {use_model} returned empty — retrying with {OLLAMA_MODEL_ALT}")
        result = _call(OLLAMA_MODEL_ALT)

    if not result:
        raise RuntimeError("Both models returned empty response")

    return result


def _parse_json_from_response(raw: str) -> dict | list:
    """
    Strips markdown fences, think blocks, escaped underscores, then parses JSON.
    Raises ValueError if JSON can't be parsed.
    """
    # Remove thinking blocks if present (<think>...</think>)
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
    # Strip markdown fences
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
        raw = raw.rstrip("`").strip()
    # Fix LLaVA markdown-escaped underscores: roll\_number → roll_number
    raw = raw.replace("\\_", "_")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass

    # Vision/text models sometimes add prose or repeated JSON examples. Decode
    # complete objects independently instead of greedily merging them together.
    decoder = json.JSONDecoder()
    candidates = []
    for index, char in enumerate(raw):
        if char not in "{[":
            continue
        try:
            value, _ = decoder.raw_decode(raw[index:])
            candidates.append(value)
        except json.JSONDecodeError:
            continue
    for value in reversed(candidates):
        if isinstance(value, dict) and "questions" in value:
            return value
    if candidates:
        return candidates[-1]
    raise ValueError("The local model did not return valid JSON.")


class AIQuestionGeneratorService:
    def __init__(self):
        # No API key needed — everything is local via Ollama
        self._ollama_available = None  # lazy-check
        self.used_fallback = False
        self.fallback_reason = ""

    def _check_ollama(self) -> bool:
        """Returns True if Ollama is reachable."""
        if self._ollama_available is not None:
            return self._ollama_available
        try:
            urllib.request.urlopen(f"{OLLAMA_BASE_URL}/api/tags", timeout=3)
            self._ollama_available = True
        except Exception:
            self._ollama_available = False
        return self._ollama_available

    def generate_questions(
        self,
        subject_name: str,
        syllabus_topics: list,
        count: int = 5,
        question_type: str = "MCQ",
        difficulty: str = "MEDIUM",
        custom_prompt: str = "",
    ) -> list:
        """
        Orchestrates AI question generation.
        Returns a list of clean question dicts.
        """
        count = max(1, min(int(count), 5))  # Keep each local generation batch lightweight.

        if self._check_ollama():
            generated = []
            # Qwen on this machine can truncate or garble multi-question
            # arrays. Generate one question per request so each JSON response
            # stays small, and only fall back for an individual failed item.
            for offset in range(count):
                batch_count = 1
                batch_topics = syllabus_topics
                if syllabus_topics:
                    batch_topics = [syllabus_topics[offset % len(syllabus_topics)]]
                earlier_questions = [
                    question.get("question_text", "") for question in generated[-4:]
                    if question.get("question_text")
                ]
                batch_prompt = custom_prompt
                if earlier_questions:
                    avoid = " | ".join(earlier_questions)
                    diversity_note = f"Make this question different; do not repeat these: {avoid}."
                    batch_prompt = f"{custom_prompt} {diversity_note}".strip()
                try:
                    batch = self._generate_with_ollama(
                        subject_name, batch_topics, batch_count,
                        question_type, difficulty, batch_prompt
                    )
                except Exception as e:
                    self.used_fallback = True
                    if not self.fallback_reason:
                        self.fallback_reason = str(e)
                    print(f"[AI Service Warning] Ollama failed ({e}), using fallback for this batch.")
                    batch = self._generate_fallback_questions(
                        subject_name, syllabus_topics, batch_count,
                        question_type, difficulty, custom_prompt
                    )
                generated.extend(batch)
            return generated
        else:
            self.used_fallback = True
            self.fallback_reason = "Ollama is not running."

        return self._generate_fallback_questions(
            subject_name, syllabus_topics, count, question_type, difficulty, custom_prompt
        )

    def _generate_with_ollama(
        self,
        subject_name: str,
        syllabus_topics: list,
        count: int,
        question_type: str,
        difficulty: str,
        custom_prompt: str,
    ) -> list:
        """Generates questions using the configured local Ollama model."""
        topics_text = "\n".join(syllabus_topics) if syllabus_topics else subject_name
        topics_text = topics_text[:1500]
        if question_type == "MCQ":
            format_rules = "Question max 12 words; four distinct options max 4 words each; correct_answer A/B/C/D."
            example = '{"question_text":"...","option_a":"...","option_b":"...","option_c":"...","option_d":"...","correct_answer":"A"}'
            tokens_per_question = 72
        elif question_type == "TRUE_FALSE":
            format_rules = "Question max 12 words; option_a True, option_b False; correct_answer True or False."
            example = '{"question_text":"...","correct_answer":"True"}'
            tokens_per_question = 48
        else:
            format_rules = "Question max 18 words; include a concise sample solution (max 30 words) in correct_answer."
            example = '{"question_text":"...","correct_answer":"Sample solution..."}'
            tokens_per_question = 100

        prompt = (
            f"Write {count} concise {difficulty.lower()} {question_type} exam question(s) for {subject_name}. "
            f"Use only these syllabus topics: {topics_text}. Extra focus: {custom_prompt or 'none'}. "
            f"{format_rules} Keep wording and options brief. Return only compact valid JSON shaped like "
            f'{{"questions":[{example}]}} with exactly {count} item(s).'
        )

        raw = _ollama_chat(
            prompt,
            temperature=0.55,
            num_predict=min(768, max(256, count * tokens_per_question + 128)),
            num_ctx=1536,
            # Five questions can take longer than the previous 45-second
            # network timeout on a laptop; let Ollama finish instead of
            # silently replacing a valid generation with fallback questions.
            timeout=120,
        )
        data = _parse_json_from_response(raw)
        questions = data.get("questions", []) if isinstance(data, dict) else data
        if not isinstance(questions, list):
            raise ValueError("The local model did not return a question list.")

        normalized = []
        for item in questions[:count]:
            if not isinstance(item, dict) or not item.get("question_text"):
                continue
            question = dict(item)
            question["question_type"] = question_type
            question["difficulty"] = difficulty
            question["marks"] = int(question.get("marks") or (1 if question_type == "TRUE_FALSE" else 5 if question_type == "DESCRIPTIVE" else 2))
            if question_type == "MCQ":
                for option in ("option_a", "option_b", "option_c", "option_d"):
                    question[option] = str(question.get(option, ""))
                answer = str(question.get("correct_answer", "A")).strip().upper()
                question["correct_answer"] = answer if answer in {"A", "B", "C", "D"} else "A"
            elif question_type == "TRUE_FALSE":
                question.update({"option_a": "True", "option_b": "False", "option_c": "", "option_d": ""})
                answer = str(question.get("correct_answer", "True")).strip().title()
                question["correct_answer"] = answer if answer in {"True", "False"} else "True"
            else:
                question.update({"option_a": "", "option_b": "", "option_c": "", "option_d": ""})
                question["correct_answer"] = str(question.get("correct_answer", ""))
            normalized.append(question)
        if not normalized:
            raise ValueError("The local model returned no usable questions.")
        return normalized

    def _generate_fallback_questions(
        self,
        subject_name: str,
        syllabus_topics: list,
        count: int,
        question_type: str,
        difficulty: str,
        custom_prompt: str,
    ) -> list:
        """Template-based fallback when Ollama is offline."""
        topics = [t for t in syllabus_topics if len(t) > 3] if syllabus_topics else [subject_name]
        generated = []

        for i in range(count):
            topic = topics[i % len(topics)]
            clean_topic = re.sub(r"^[\-\*\s\d\.\)]+", "", topic).strip() or subject_name

            if question_type == "MCQ":
                q_doc = {
                    "question_text": f"Which of the following statements is true regarding {clean_topic} in {subject_name}?",
                    "question_type": "MCQ",
                    "difficulty": difficulty,
                    "marks": 2,
                    "option_a": f"It defines the primary mechanism for {clean_topic}.",
                    "option_b": f"It is unrelated to {subject_name}.",
                    "option_c": "It only applies to legacy systems.",
                    "option_d": "None of the above.",
                    "correct_answer": "A",
                }
            elif question_type == "TRUE_FALSE":
                q_doc = {
                    "question_text": f"True or False: {clean_topic} plays a fundamental role in {subject_name}.",
                    "question_type": "TRUE_FALSE",
                    "difficulty": difficulty,
                    "marks": 1,
                    "option_a": "True",
                    "option_b": "False",
                    "option_c": "",
                    "option_d": "",
                    "correct_answer": "True",
                }
            else:
                q_doc = {
                    "question_text": f"Explain in detail the key concepts and applications of {clean_topic} within {subject_name}.",
                    "question_type": "DESCRIPTIVE",
                    "difficulty": difficulty,
                    "marks": 5,
                    "option_a": "",
                    "option_b": "",
                    "option_c": "",
                    "option_d": "",
                    "correct_answer": f"Sample Solution: Key principles of {clean_topic} involve structural components, workflow rules, and optimization guidelines in {subject_name}.",
                }

            generated.append(q_doc)

        return generated

    # ──────────────────────────────────────────────────────────────────────────
    # Student Performance Analysis
    # ──────────────────────────────────────────────────────────────────────────

    def analyze_student_performance(
        self,
        subject_name: str,
        wrong_questions: list,
        correct_questions: list,
        exam_title: str = "",
    ) -> dict:
        """
        Analyses a student's exam results locally via Ollama.
        Returns weak/strong topics, study suggestions, and YouTube links.
        """
        if self._check_ollama():
            try:
                return self._analyze_with_ollama(
                    subject_name, wrong_questions, correct_questions, exam_title
                )
            except Exception as e:
                print(f"[AI Analytics Warning] Ollama failed ({e}), using fallback.")

        return self._analyze_fallback(subject_name, wrong_questions, correct_questions)

    def _analyze_with_ollama(
        self, subject_name, wrong_questions, correct_questions, exam_title
    ) -> dict:
        wrong_text = "\n".join(
            [f"- {q.get('question_text', '')} (Answered: '{q.get('student_answer', '')}')"
             for q in wrong_questions]
        ) or "None"
        correct_text = "\n".join(
            [f"- {q.get('question_text', '')} (Answered: '{q.get('student_answer', '')}')"
             for q in correct_questions]
        ) or "None"

        prompt = f"""You are an academic performance coach. A student completed the exam: "{exam_title}" in subject "{subject_name}".

QUESTIONS THE STUDENT GOT WRONG:
{wrong_text}

QUESTIONS THE STUDENT ANSWERED CORRECTLY:
{correct_text}

Analyse the student's performance and return ONLY valid JSON (no explanation, no markdown):
{{
    "weak_topics": ["topic1", "topic2", "topic3"],
    "strong_topics": ["topic1", "topic2"],
    "study_suggestions": [
        "Actionable tip 1",
        "Actionable tip 2",
        "Actionable tip 3"
    ],
    "youtube_links": [
        {{
            "title": "Descriptive video title for topic",
            "url": "https://www.youtube.com/results?search_query=relevant+search+terms"
        }}
    ]
}}

Rules:
- weak_topics: max 5, inferred from wrong questions
- strong_topics: max 3, inferred from correct questions
- study_suggestions: max 4, specific and actionable
- youtube_links: 3 to 5 links, one per weak topic, YouTube search URLs only"""

        raw = _ollama_chat(prompt, temperature=0.4)
        return json.loads(_parse_json_from_response(raw) if isinstance(_parse_json_from_response(raw), str) else json.dumps(_parse_json_from_response(raw)))

    def _analyze_fallback(self, subject_name, wrong_questions, correct_questions) -> dict:
        """Fallback when Ollama is offline."""
        import urllib.parse
        weak = [f"{subject_name} fundamentals"] if wrong_questions else []
        strong = [f"{subject_name} concepts"] if correct_questions else []
        query = urllib.parse.quote(f"{subject_name} exam concepts explained")
        return {
            "weak_topics": weak,
            "strong_topics": strong,
            "study_suggestions": [
                f"Review the core concepts of {subject_name}.",
                "Practice more questions on the topics you missed.",
                "Re-read your syllabus notes on weak areas.",
            ],
            "youtube_links": [
                {
                    "title": f"{subject_name} – Full Concept Review",
                    "url": f"https://www.youtube.com/results?search_query={query}",
                }
            ],
        }

    # ──────────────────────────────────────────────────────────────────────────
    # AI Descriptive Answer Grader
    # ──────────────────────────────────────────────────────────────────────────

    def grade_descriptive_answer(
        self,
        question_text: str,
        sample_answer: str,
        student_answer: str,
        max_marks: int = 5,
    ) -> dict:
        """
        Grades a descriptive answer locally via Ollama.
        Returns awarded_marks, feedback, key_points_covered, key_points_missing.
        """
        if not student_answer or not student_answer.strip():
            return {
                "awarded_marks": 0,
                "feedback": "No answer was provided for this question.",
                "key_points_covered": [],
                "key_points_missing": ["Full answer required"],
            }

        if self._check_ollama():
            try:
                return self._grade_with_ollama(
                    question_text, sample_answer, student_answer, max_marks
                )
            except Exception as e:
                print(f"[AI Grader Warning] Ollama grading failed ({e}), using keyword fallback.")

        return self._grade_fallback(question_text, sample_answer, student_answer, max_marks)

    def _grade_with_ollama(
        self,
        question_text: str,
        sample_answer: str,
        student_answer: str,
        max_marks: int,
    ) -> dict:
        """Grades a descriptive answer using the configured local Ollama model."""
        prompt = f"""You are an academic examiner evaluating a student's descriptive answer.

QUESTION:
{question_text}

SAMPLE CORRECT ANSWER (Teacher's Reference):
{sample_answer}

STUDENT'S SUBMITTED ANSWER:
{student_answer}

MAXIMUM MARKS FOR THIS QUESTION: {max_marks}

Evaluate the student's answer based on:
1. Accuracy of key concepts
2. Completeness relative to the sample answer
3. Clarity of explanation

Return ONLY valid JSON (no explanation, no markdown):
{{
    "awarded_marks": <integer between 0 and {max_marks}>,
    "feedback": "<2-3 sentences of constructive student-friendly feedback>",
    "key_points_covered": ["<concept 1>", "<concept 2>"],
    "key_points_missing": ["<missing concept 1>", "<missing concept 2>"]
}}

Rules:
- awarded_marks must be an integer from 0 to {max_marks}
- feedback must be encouraging, specific, and constructive
- key_points_covered: max 4 concepts the student correctly addressed
- key_points_missing: max 4 important concepts the student missed
- If the answer is completely unrelated, awarded_marks = 0"""

        raw = _ollama_chat(prompt, temperature=0.2)
        data = _parse_json_from_response(raw)
        if isinstance(data, str):
            data = json.loads(data)
        data["awarded_marks"] = max(0, min(int(data.get("awarded_marks", 0)), max_marks))
        return data

    def _grade_fallback(
        self,
        question_text: str,
        sample_answer: str,
        student_answer: str,
        max_marks: int,
    ) -> dict:
        """Keyword-overlap fallback grader when Ollama is offline."""
        def tokenise(text):
            return set(re.sub(r"[^\w\s]", "", text.lower()).split())

        sample_tokens  = tokenise(sample_answer)
        student_tokens = tokenise(student_answer)

        if not sample_tokens:
            return {
                "awarded_marks": 0,
                "feedback": "No sample answer available to grade against.",
                "key_points_covered": [],
                "key_points_missing": [],
            }

        overlap = len(sample_tokens & student_tokens)
        jaccard = overlap / len(sample_tokens | student_tokens) if (sample_tokens | student_tokens) else 0

        raw_score = jaccard * max_marks * 1.5
        awarded   = max(0, min(round(raw_score), max_marks))

        covered  = list(sample_tokens & student_tokens)[:4]
        missing  = list(sample_tokens - student_tokens)[:4]

        if awarded == max_marks:
            feedback = "Excellent answer! You have covered all key concepts clearly."
        elif awarded >= max_marks * 0.6:
            feedback = "Good attempt. You covered several key concepts but could expand on some areas."
        elif awarded >= max_marks * 0.3:
            feedback = "Partial credit awarded. Review the sample answer to strengthen your response."
        else:
            feedback = "Your answer needs significant improvement. Please revisit the topic."

        return {
            "awarded_marks": awarded,
            "feedback": feedback,
            "key_points_covered": covered,
            "key_points_missing": missing,
        }
