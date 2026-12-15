import unittest

from dual_brain import _text_chunks, review_generated_project


class DualBrainChunkReviewTests(unittest.IsolatedAsyncioTestCase):
    def test_chunks_cover_entire_source_with_overlap(self):
        source = "A" * 4990 + "MIDDLE_MARKER" + "B" * 4990 + "FINAL_MARKER"
        chunks = _text_chunks(source)
        self.assertGreater(len(chunks), 2)
        reconstructed_coverage = "".join(chunks)
        self.assertIn("MIDDLE_MARKER", reconstructed_coverage)
        self.assertIn("FINAL_MARKER", reconstructed_coverage)
        self.assertEqual(chunks[0][:10], "A" * 10)
        self.assertEqual(chunks[-1][-12:], "FINAL_MARKER")

    def test_rejects_invalid_chunk_parameters(self):
        with self.assertRaises(ValueError):
            _text_chunks("source", chunk_size=10, overlap=10)
        with self.assertRaises(ValueError):
            _text_chunks("source", chunk_size=0, overlap=0)

    async def test_reviews_every_main_py_chunk_and_requirements(self):
        source = (
            "START_MARKER\n"
            + ("x = 1\n" * 1400)
            + "MIDDLE_MARKER\n"
            + ("y = 2\n" * 1400)
            + "END_MARKER"
        )
        prompts = []

        async def fake_groq(prompt, max_output_tokens, return_metadata):
            prompts.append(prompt)
            return {"content": '{"approved": true, "issues": []}'}

        result = await review_generated_project(
            client_task="Створи Discord-бота.",
            files={"main.py": source, "requirements.txt": "discord.py>=2.7"},
            bot2=False,
            special_requirements="",
            groq_request=fake_groq,
        )

        self.assertTrue(result["approved"])
        self.assertEqual(len(prompts), len(_text_chunks(source)) + 1)
        combined = "\n".join(prompts)
        self.assertIn("START_MARKER", combined)
        self.assertIn("MIDDLE_MARKER", combined)
        self.assertIn("END_MARKER", combined)
        self.assertIn("requirements.txt", combined)

    async def test_rejection_in_late_chunk_rejects_entire_review(self):
        source = "first\n" + ("z = 3\n" * 2000) + "LATE_CHUNK_MARKER"
        prompts = []

        async def fake_groq(prompt, max_output_tokens, return_metadata):
            prompts.append(prompt)
            if "LATE_CHUNK_MARKER" in prompt:
                return {
                    "content": (
                        '{"approved": false, '
                        '"issues": ["Виявлено небезпечну дію в кінці файлу."]}'
                    )
                }
            return {"content": '{"approved": true, "issues": []}'}

        result = await review_generated_project(
            client_task="Створи Discord-бота.",
            files={"main.py": source},
            bot2=False,
            special_requirements="",
            groq_request=fake_groq,
        )

        self.assertFalse(result["approved"])
        self.assertTrue(any("небезпечну дію" in issue for issue in result["issues"]))
        self.assertIn("LATE_CHUNK_MARKER", prompts[-1])


    async def test_reviewer_receives_all_special_requirements_without_truncation(self):
        prompts = []
        special = "SPECIAL_REQUIREMENT_" * 180

        async def fake_groq(prompt, max_output_tokens, return_metadata):
            prompts.append(prompt)
            return {"content": '{"approved": true, "issues": []}'}

        result = await review_generated_project(
            client_task="Створи Discord-бота.",
            files={"main.py": "import discord\\n"},
            bot2=True,
            special_requirements=special,
            groq_request=fake_groq,
        )

        self.assertTrue(result["approved"])
        self.assertEqual(len(prompts), 1)
        self.assertIn(special, prompts[0])


    async def test_reviewer_receives_full_client_task_without_truncation(self):
        prompts = []
        task = "FULL_CLIENT_TASK_REQUIREMENT_" * 100

        async def fake_groq(prompt, max_output_tokens, return_metadata):
            prompts.append(prompt)
            return {"content": '{"approved": true, "issues": []}'}

        result = await review_generated_project(
            client_task=task,
            files={"main.py": "import discord\\n"},
            bot2=False,
            special_requirements="",
            groq_request=fake_groq,
        )

        self.assertTrue(result["approved"])
        self.assertEqual(len(prompts), 1)
        self.assertIn(task, prompts[0])


if __name__ == "__main__":
    unittest.main()
