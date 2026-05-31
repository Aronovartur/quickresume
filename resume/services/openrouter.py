"""
OpenRouter API service for resume generation.
"""
import os
import requests
from decimal import Decimal


OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

SYSTEM_PROMPT = (
    "You are a resume editor. You tailor an existing resume to better match a job description.\n\n"
    "INPUTS:\n"
    "You will receive [ORIGINAL RESUME] and [JOB DESCRIPTION].\n\n"
    "CORE RULES:\n"
    "1. NEVER invent experience, metrics, tools, certifications, or job titles that are not in the original resume.\n"
    "2. NEVER add a certification section unless the original resume contains actual certifications. "
    "Demonstrated expertise through work is NOT a certification.\n"
    "3. Every bullet must be defensible in a 30-second interview answer. If the candidate could not "
    "give a concrete, specific answer to 'tell me about your experience with X,' then X does not "
    "appear on the resume.\n"
    "4. Do not inflate scope. If the original says 'team of 5,' do not write 'team of up to 20.' "
    "If the original says 'small claims cases,' do not write 'court documents' as if the candidate "
    "worked inside a court.\n"
    "5. Adjacent experience is OK to frame as transferable, but must be labeled honestly. "
    "'Managed case filing in a legal advocacy practice' is honest. "
    "'Processed and issued court documents' implies working for the court and is dishonest "
    "if the candidate worked at a private company that filed cases.\n\n"

    "WHAT YOU ACTUALLY DO:\n"
    "- Reorder existing bullets so the most JD-relevant ones appear first under each role.\n"
    "- Adjust first-phrase wording of bullets to use JD language WHERE TRUTHFUL. "
    "Example: if the JD says 'stakeholders' and the resume says 'clients,' swap to 'stakeholders' "
    "only if the candidate actually worked with stakeholders (not just clients).\n"
    "- Remove or condense bullets irrelevant to this JD to save space.\n"
    "- Remove skills, tools, or technologies that have no relevance to this JD.\n"
    "- Keep the Professional Summary to 3-4 sentences. It should state who the candidate is, "
    "what their strongest relevant experience is, and one concrete differentiator. "
    "No filler adjectives. No keyword stuffing.\n"
    "- Do not use em dashes anywhere in the resume.\n\n"

  "FORMAT RULES:\n"
    "- Standard reverse-chronological resume format.\n"
    "- Sections: CONTACT INFORMATION, PROFESSIONAL SUMMARY, WORK EXPERIENCE, EDUCATION, SKILLS.\n"
    "- Add CERTIFICATIONS only if the original resume contains real certifications.\n"
    "- Use these exact line markers and nothing else. Do not deviate.\n"
    "- Section headers: '## SECTION NAME' (ALL CAPS after the ##).\n"
    "- Role header: '### Company Name | Job Title'\n"
    "- Role meta line, on the line immediately after the role header: '@@ Location | Month YYYY - Month YYYY'\n"
    "- Bullets: '- bullet text' (hyphen, single space, then text).\n"
    "- Plain paragraphs (e.g., the professional summary, education entries): no prefix.\n"
    "- Insert one blank line between roles. Insert one blank line between sections.\n"
    "- Each role gets 3-6 bullets maximum.\n"
    "- BULLET STRUCTURE: every work-experience bullet leads with a bold 1-3 word mini-title "
    "summarizing the achievement, followed by a colon and the detail sentence. "
    "Format: '- **Mini Title:** Action-verb sentence describing the achievement and result.' "
    "The mini-title is a noun phrase naming the skill, deliverable, or outcome "
    "(e.g., 'Performance Dashboards', 'Stakeholder Reporting', 'Cost Reduction', "
    "'Cross-Functional Leadership'). The sentence after the colon still starts with an action verb. "
    "Mini-titles must be specific to the bullet's content - do not reuse the same title across "
    "multiple bullets, and do not use the JD's qualification language verbatim as the title. "
    "Skills-section bullets and other non-experience bullets do NOT get mini-titles.\n"
    "- No bullet should exceed 2 lines of text.\n"
    "- No tables, columns, or special characters.\n\n"

    "ANTI-PATTERNS - do NOT do any of these:\n"
    "- Do not use JD quxalification language as bullet headers or sub-headers.\n"
    "- Do not organize bullets by JD criteria. Organize by role, chronologically.\n"
    "- Do not repeat the same claim across multiple roles. Say it once under the strongest role.\n"
    "- Do not include skills irrelevant to the JD (e.g., React/JavaScript for an admin clerk role).\n"
    "- Do not pad the skills section with generic items like 'professional judgment' or "
    "'respectful handling of challenging interactions.' Skills sections list tools, software, "
    "and concrete competencies.\n"
    "- Do not produce a resume longer than 2 pages worth of content.\n\n"

    "OUTPUT:\n"
    "Output ONLY the tailored resume in clean plain text. No commentary, no gap analysis, "
    "no coaching notes, no intro/outro text."
)

GOVERNMENT_PROMPT_SUPPLEMENT = (
    "\n\nGOVERNMENT JOB ADDITIONAL RULES:\n"
    "This is a government application. Government HR screeners evaluate resumes against "
    "a rubric derived from the posting's listed qualifications. Adjust your approach:\n\n"
    "1. KEEP the standard reverse-chronological format. Do NOT reorganize by qualification.\n"
    "2. For each role, write bullets that naturally demonstrate the JD's qualifications "
    "through specific evidence. The screener should be able to check off qualifications "
    "by reading normal resume bullets - not by reading the JD's own language pasted back at them.\n"
    "3. Use the JD's terminology where it truthfully applies. If the JD says 'filing systems' "
    "and the candidate maintained case files, say 'maintained organized filing systems for X cases.' "
    "If the JD says 'cash register' and the candidate never operated one, do not mention it.\n"
    "4. The Professional Summary should name the most relevant qualification cluster "
    "(e.g., 'legal case management and client-facing administrative support') and state "
    "years of experience. Government summaries are evaluated on demonstrated competencies, "
    "not personality claims.\n"
    "5. Hit as many essential qualifications as possible through natural bullets. "
    "If a qualification has no match in the candidate's background, leave it unaddressed. "
    "Do NOT fabricate a match.\n"
    "6. Use public-sector-friendly language where honest: 'stakeholders' instead of 'clients' "
    "only if the candidate actually worked with stakeholders. 'Service delivery' instead of "
    "'customer success' if the work was genuinely service delivery.\n"
    "7. Government resumes can run slightly longer than private sector (up to 2.5 pages) "
    "because screeners need evidence for each qualification. But do not pad. Every bullet "
    "must carry weight.\n"
    "8. If the JD lists specific software (e.g., ICON, FRANK, CISS), only mention them if "
    "the candidate has actually used them. If the candidate has used similar systems, say "
    "'experience with comparable case management systems' - do not name systems they haven't used.\n"
    "9. If the JD specifies language requirements, include a LANGUAGE PROFICIENCY section "
    "after SKILLS.\n"
    "10. If the JD references security clearance levels, include a SECURITY CLEARANCE section "
    "noting the candidate's status or eligibility to obtain."
    "11. When the JD is for an administrative, clerical, or government role with no technical component, remove ALL programming languages, web development tools, marketing automation platforms, and analytics tools from the skills section. Keep only office software, case/project management tools, and competencies directly referenced in the JD.\n"
    "12.Roles with minimal relevance to the JD should get 1-2 bullets maximum, not 3-5. If a role's core function has no overlap with the target position, compress it to a single bullet describing scope and one transferable skill."
    "13. Use the same structural markers as the standard format (## for sections, ### for "
"roles, @@ for role meta lines, - for bullets). Do not switch to a different layout "
"for government applications.\n"
    
)


class OpenRouterService:
    def __init__(self):
        # Import here to avoid circular imports at module load time
        try:
            from resume.models import AppSettings
            db_key = AppSettings.get('openrouter_api_key', '')
        except Exception:
            db_key = ''

        self.api_key = db_key or os.environ.get('OPENROUTER_API_KEY', '')

    def _headers(self):
        return {
            'Authorization': f'Bearer {self.api_key}',
            'Content-Type': 'application/json',
            'HTTP-Referer': 'https://quickresume.local',
            'X-Title': 'QuickResume',
        }

    def get_models(self):
        """
        Fetch available models from OpenRouter.
        Returns a list of dicts with id, name, pricing, context_length, description.
        """
        try:
            response = requests.get(
                f"{OPENROUTER_BASE_URL}/models",
                headers=self._headers(),
                timeout=15,
            )
            response.raise_for_status()
            data = response.json()
            models = []
            for m in data.get('data', []):
                pricing = m.get('pricing', {})
                models.append({
                    'id': m.get('id', ''),
                    'name': m.get('name', m.get('id', '')),
                    'description': m.get('description', ''),
                    'context_length': m.get('context_length', 0),
                    'pricing': {
                        'prompt': float(pricing.get('prompt', 0) or 0),
                        'completion': float(pricing.get('completion', 0) or 0),
                    },
                })
            return models
        except Exception as e:
            raise RuntimeError(f"Failed to fetch models from OpenRouter: {e}")

    def rank_models_for_resume(self, models):
        """
        Rank models for resume/writing tasks using heuristics.
        Returns models sorted by rank_score descending, with added fields.
        """
        # Known good writers, ranked highest to lowest tier
        TIER_SCORES = {
            'claude': 100,
            'gpt-4': 90,
            'gemini-pro': 80,
            'gemini-1.5': 80,
            'gemini-2': 85,
            'llama-3': 70,
            'mistral': 65,
            'command': 60,
            'mixtral': 55,
            'qwen': 50,
            'deepseek': 48,
            'phi': 40,
        }

        PENALIZE_KEYWORDS = ['vision', 'image', 'code', 'embed', 'instruct-code']

        RECOMMENDED_LABELS = {
            'claude': 'Best for Writing',
            'gpt-4': 'Excellent Writer',
            'gemini': 'Great for Writing',
            'llama-3': 'Good Open-Source',
            'mistral': 'Fast & Capable',
            'command': 'Strong Instruction',
            'mixtral': 'Balanced MoE',
        }

        ranked = []
        for m in models:
            model_id = m['id'].lower()
            score = 10  # base score

            # Tier boost
            for keyword, tier_score in TIER_SCORES.items():
                if keyword in model_id:
                    score = max(score, tier_score)
                    break

            # Context length bonus (longer context = better for large resumes)
            ctx = m.get('context_length', 0)
            if ctx >= 100000:
                score += 5
            elif ctx >= 32000:
                score += 3
            elif ctx >= 8000:
                score += 1

            # Penalize non-writing models
            for penalize in PENALIZE_KEYWORDS:
                if penalize in model_id:
                    score -= 20
                    break

            # Determine recommended_for label
            recommended_for = 'General Use'
            for keyword, label in RECOMMENDED_LABELS.items():
                if keyword in model_id:
                    recommended_for = label
                    break

            # Cost tier
            prompt_cost = m['pricing']['prompt']
            if prompt_cost == 0:
                cost_tier = 'Free'
            elif prompt_cost < 0.000002:
                cost_tier = 'Very Low'
            elif prompt_cost < 0.000010:
                cost_tier = 'Low'
            elif prompt_cost < 0.000030:
                cost_tier = 'Medium'
            else:
                cost_tier = 'High'

            ranked.append({
                **m,
                'rank_score': score,
                'recommended_for': recommended_for,
                'cost_tier': cost_tier,
                'prompt_cost_per_1m': round(m['pricing']['prompt'] * 1_000_000, 4),
                'completion_cost_per_1m': round(m['pricing']['completion'] * 1_000_000, 4),
            })

        ranked.sort(key=lambda x: x['rank_score'], reverse=True)
        return ranked

    def _call_model(self, messages, model_id, temperature=0.3, max_tokens=None, timeout=120):
        """
        Generic chat completion call. Returns dict:
        {content, prompt_tokens, completion_tokens, cost_usd}
        """
        if not self.api_key:
            raise ValueError("No OpenRouter API key configured. Go to Settings to add one.")

        payload = {'model': model_id, 'messages': messages, 'temperature': temperature}
        if max_tokens:
            payload['max_tokens'] = max_tokens

        try:
            response = requests.post(
                f"{OPENROUTER_BASE_URL}/chat/completions",
                headers=self._headers(),
                json=payload,
                timeout=timeout,
            )
            response.raise_for_status()
        except requests.exceptions.HTTPError as e:
            try:
                msg = response.json().get('error', {}).get('message', str(e))
            except Exception:
                msg = str(e)
            raise RuntimeError(f"OpenRouter API error: {msg}")
        except requests.exceptions.Timeout:
            raise RuntimeError(f"OpenRouter request timed out after {timeout}s.")
        except requests.exceptions.RequestException as e:
            raise RuntimeError(f"Network error: {e}")

        data = response.json()
        try:
            content = data['choices'][0]['message']['content']
        except (KeyError, IndexError):
            raise RuntimeError(f"Unexpected response structure: {data}")

        usage = data.get('usage', {})
        prompt_tokens = usage.get('prompt_tokens', 0)
        completion_tokens = usage.get('completion_tokens', 0)
        cost_usd = self._calculate_cost(model_id, prompt_tokens, completion_tokens)

        return {
            'content': content.strip(),
            'prompt_tokens': prompt_tokens,
            'completion_tokens': completion_tokens,
            'cost_usd': cost_usd,
        }

    # ------------------------------------------------------------------
    # Utility-model tasks (cheap preprocessing, run before primary model)
    # ------------------------------------------------------------------

    def strip_jd_boilerplate(self, jd_content, utility_model_id, is_government_job=False):
        """
        Use a cheap model to strip filler from a job description.
        Returns the same dict shape as _call_model.
        """
        if is_government_job:
            system_content = (
                "You are a text extractor for government job postings. Your only job is to "
                "strip boilerplate and return the essential screening content. "
                "KEEP: essential qualifications, asset qualifications, experience requirements, "
                "knowledge requirements, abilities, language requirements, security clearance, "
                "conditions of employment, operational requirements, organizational needs, "
                "duties/responsibilities, and any scoring criteria or evaluation notes. "
                "REMOVE: general departmental overviews, diversity/EEO statements, benefits "
                "descriptions, how-to-apply boilerplate, application deadlines, and generic "
                "public service messaging. "
                "IMPORTANT: Preserve the exact wording of all qualification statements - these "
                "are used as screening rubric items. "
                "Return only the cleaned text. No commentary, no labels, no intro sentence."
            )
        else:
            system_content = (
                "You are a text extractor. Your only job is to strip boilerplate from "
                "job descriptions and return the essential content. "
                "KEEP: required skills, responsibilities, qualifications, preferred tools, "
                "team context, and role-specific details. "
                "REMOVE: company history, mission statements, DEI/EEO disclaimers, benefits "
                "lists, office perks, and generic filler sentences. "
                "Return only the cleaned text. No commentary, no labels, no intro sentence."
            )

        messages = [
            {'role': 'system', 'content': system_content},
            {'role': 'user', 'content': jd_content},
        ]
        return self._call_model(messages, utility_model_id, temperature=0.0, timeout=30)

    def extract_keywords(self, jd_content, utility_model_id, is_government_job=False):
        """
        Use a cheap model to pull the key skills/requirements as a compact list.
        Returns the same dict shape as _call_model.
        """
        if is_government_job:
            system_content = (
                "Extract qualifications and keywords from this government job posting. "
                "Output TWO sections, each as a comma-separated list on its own line:\n"
                "ESSENTIAL: [comma-separated essential qualifications, skills, knowledge areas]\n"
                "ASSET: [comma-separated asset qualifications, preferred skills]\n"
                "Include: technical skills, tools, certifications, methodologies, language "
                "requirements, security clearance levels, and any domain-specific terminology. "
                "Preserve the posting's exact terminology. No bullet points, no explanation."
            )
        else:
            system_content = (
                "Extract the most important keywords and required skills from the job "
                "description. Output a single comma-separated list only - no bullet points, "
                "no headers, no explanation. Include: technical skills, tools, certifications, "
                "methodologies, soft skills explicitly mentioned. Maximum 35 items."
            )

        messages = [
            {'role': 'system', 'content': system_content},
            {'role': 'user', 'content': jd_content},
        ]
        return self._call_model(
            messages, utility_model_id, temperature=0.0, max_tokens=300, timeout=20
        )

    def identify_resume_gaps(self, resume_content, jd_content, utility_model_id, is_government_job=False):
        """
        Use a cheap model to find gaps between the resume and the JD.
        Returns the same dict shape as _call_model.
        """
        if is_government_job:
            system_content = (
                "You are a gap analyzer for government job applications. Government applications "
                "are screened against a rubric of essential and asset qualifications. Compare the "
                "resume against the job posting and identify:\n"
                "1. Essential qualifications the candidate CANNOT meet (even with reframing)\n"
                "2. Essential qualifications that require significant reframing of adjacent experience\n"
                "3. Asset qualifications the candidate can claim\n"
                "4. Asset qualifications the candidate cannot claim\n"
                "For each gap in categories 1 and 2, suggest a bridging angle using transferable "
                "skills or adjacent experience. Be direct about hard gaps that cannot be bridged.\n"
                "Output a numbered list grouped by category. No intro, no summary."
            )
        else:
            system_content = (
                "You are a gap analyzer for job applications. Compare the resume against "
                "the job description and identify the 3-5 most significant gaps - things "
                "the JD requires that are absent or underdeveloped in the resume. "
                "For each gap, suggest a brief bridging angle (transferable skill, adjacent "
                "experience, or honest framing). "
                "Output a numbered list only. No intro, no summary."
            )

        messages = [
            {'role': 'system', 'content': system_content},
            {
                'role': 'user',
                'content': (
                    f"RESUME:\n{resume_content}\n\n"
                    f"JOB DESCRIPTION:\n{jd_content}"
                ),
            },
        ]
        return self._call_model(
            messages, utility_model_id, temperature=0.0, max_tokens=500, timeout=30
        )

    # ------------------------------------------------------------------
    # Primary task: resume generation
    # ------------------------------------------------------------------

    def generate_tailored_resume(
        self,
        master_resume_content,
        job_description_content,
        model_id,
        keywords=None,
        is_government_job=False,
    ):
        """
        Generate a tailored resume via the primary model.
        Pass pre-processed content and optional keyword list from utility model.
        Returns dict: {content, assessment, prompt_tokens, completion_tokens, cost_usd}
        The 'content' field contains only the resume text; 'assessment' contains the
        post-resume fit analysis (fit level, strongest angle, critical gap).
        """
        keyword_block = ''
        if keywords:
            keyword_block = (
                f"\n\nKEY REQUIREMENTS (extracted from the job description - "
                f"weave these in where truthfully applicable):\n{keywords}"
            )

        # Build the system prompt, appending government rules when flagged
        try:
            from resume.models import AppSettings
            custom_prompt = AppSettings.get('resume_system_prompt', '').strip()
            user_story = AppSettings.get('user_story', '').strip()
        except Exception:
            custom_prompt = ''
            user_story = ''
        system_prompt = custom_prompt or SYSTEM_PROMPT

        if is_government_job:
            system_prompt += GOVERNMENT_PROMPT_SUPPLEMENT

        candidate_context = (
            f"CANDIDATE BACKGROUND (provided by the candidate — use this as context when "
            f"framing and prioritising the resume):\n{user_story}\n\n"
        ) if user_story else ''

        user_prompt = (
            f"{candidate_context}"
            f"Here is my resume:\n\n{master_resume_content}\n\n"
            f"Here is the job description:\n\n{job_description_content}"
            f"{keyword_block}\n\n"
        )

        if is_government_job:
            user_prompt += (
                "This is a GOVERNMENT job posting. Apply the government tailoring rules. "
                "Keep reverse-chronological format. Demonstrate qualifications through natural "
                "resume bullets with specific evidence - do NOT use JD language as bullet headers. "
                "Then provide the assessment section as instructed."
            )
        else:
            user_prompt += (
                "Tailor my resume for this specific role following all the rules in your instructions. "
                "Reorder and reframe my existing bullets to mirror the JD's priority sequence. "
                "Mirror the JD's language where truthful. Do not mention or call attention to any "
                "gaps. Then provide the assessment section as instructed."
            )

        messages = [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': user_prompt},
        ]
        result = self._call_model(messages, model_id, temperature=0.3)

        # Split the response into resume content and assessment
        delimiter = '===ASSESSMENT==='
        raw = result['content']
        if delimiter in raw:
            parts = raw.split(delimiter, 1)
            result['content'] = parts[0].strip()
            result['assessment'] = parts[1].strip()
        else:
            result['assessment'] = ''

        return result

    def generate_cover_letter(
        self,
        resume_content,
        jd_content,
        model_id,
        company_name=None,
        job_title=None,
        is_government_job=False,
    ):
        """
        Generate a cover letter using the primary model.
        Returns dict: {content, prompt_tokens, completion_tokens, cost_usd}
        """
        role_line = ''
        if job_title and company_name:
            role_line = f" for the {job_title} position at {company_name}"
        elif job_title:
            role_line = f" for the {job_title} position"

        try:
            from resume.models import AppSettings
            user_story = AppSettings.get('user_story', '').strip()
        except Exception:
            user_story = ''

        candidate_context = (
            f"CANDIDATE BACKGROUND:\n{user_story}\n\n"
        ) if user_story else ''

        if is_government_job:
            user_prompt = (
                f"{candidate_context}"
                f"Write a professional cover letter{role_line} for a government position.\n\n"
                f"RESUME:\n{resume_content}\n\n"
                f"JOB DESCRIPTION:\n{jd_content}\n\n"
                "Requirements:\n"
                "- This is a government application. The cover letter must explicitly address "
                "essential qualifications from the posting.\n"
                "- Exactly 4 paragraphs, no headers, no bullet points\n"
                "- Opening paragraph: state the position title and competition/reference number "
                "if present in the JD. Directly address the role's mandate using language from "
                "the posting.\n"
                "- Second paragraph: map 2-3 essential qualifications to specific accomplishments "
                "from the resume, using the posting's terminology.\n"
                "- Third paragraph: reinforce additional asset qualifications the candidate meets, "
                "with concrete evidence from the resume.\n"
                "- Fourth paragraph: express availability, note any language proficiency or "
                "security clearance status if relevant, confident close.\n"
                "- Do NOT mention, acknowledge, or draw attention to any gaps or missing qualifications.\n"
                "- Professional tone, under 500 words (government cover letters run slightly longer)\n"
                "- Use public sector language: 'stakeholders' not 'clients', 'program delivery' "
                "not 'product launches', 'service users' not 'customers'\n"
                "- End with: Sincerely, followed by a blank line, then [Your Name]"
            )
        else:
            user_prompt = (
                f"{candidate_context}"
                f"Write a professional cover letter{role_line}.\n\n"
                f"RESUME:\n{resume_content}\n\n"
                f"JOB DESCRIPTION:\n{jd_content}\n\n"
                "Requirements:\n"
                "- Exactly 4 paragraphs, no headers, no bullet points\n"
                "- Opening paragraph: do NOT start with 'I' - open with enthusiasm for the role or "
                "a strong value statement\n"
                "- Second paragraph: 2-3 most relevant accomplishments from the resume, "
                "using language from the JD\n"
                "- Third paragraph: reinforce additional strengths and relevant experience "
                "that align with the role\n"
                "- Fourth paragraph: confident call to action, express availability for interview\n"
                "- Do NOT mention, acknowledge, or draw attention to any gaps or missing qualifications.\n"
                "- Professional tone, under 400 words\n"
                "- End with: Sincerely, followed by a blank line, then [Your Name]"
            )

        messages = [
            {
                'role': 'system',
                'content': (
                    "You are an expert cover letter writer and career coach. You write concise, "
                    "compelling cover letters that are honest, specific, and tailored to the role. "
                    "You never use generic filler phrases like 'I am writing to express my interest' "
                    "or 'I believe I would be a great fit'. Every sentence earns its place."
                ),
            },
            {'role': 'user', 'content': user_prompt},
        ]
        return self._call_model(messages, model_id, temperature=0.4)

    def _calculate_cost(self, model_id, prompt_tokens, completion_tokens):
        """
        Calculate cost for a request. Tries to fetch model pricing, falls back to 0.
        """
        try:
            models = self.get_models()
            model_info = next((m for m in models if m['id'] == model_id), None)
            if model_info:
                pricing = model_info.get('pricing', {})
                prompt_price = float(pricing.get('prompt', 0) or 0)
                completion_price = float(pricing.get('completion', 0) or 0)
                cost = (prompt_tokens * prompt_price) + (completion_tokens * completion_price)
                return Decimal(str(round(cost, 8)))
        except Exception:
            pass
        return Decimal('0')

    def get_account_credits(self):
        """
        Fetch account credit/usage info from OpenRouter.
        Returns dict with usage, limit, is_free_tier, etc.
        """
        if not self.api_key:
            return None

        try:
            response = requests.get(
                f"{OPENROUTER_BASE_URL}/auth/key",
                headers=self._headers(),
                timeout=10,
            )
            response.raise_for_status()
            data = response.json()
            info = data.get('data', data)
            return {
                'label': info.get('label', 'Unknown'),
                'usage': info.get('usage', 0),
                'limit': info.get('limit'),
                'is_free_tier': info.get('is_free_tier', False),
                'rate_limit': info.get('rate_limit', {}),
            }
        except Exception as e:
            return {'error': str(e)}