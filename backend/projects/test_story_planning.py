from decimal import Decimal
import unittest

from projects.story_planning import (
    LocalPlannerUnavailable,
    PlannedScene,
    ScenePlanningBackendError,
    StoryPlan,
    StoryPlanningInputError,
    plan_story_to_scenes,
)


class StoryPlanningTests(unittest.TestCase):
    def test_scenes_preserve_source_dialogue_order_and_character_references(self):
        story = (
            "Mira entered the old house. She whispered, “Stay close!”\n\n"
            "At sunrise, Mira crossed the bridge.  "
        )

        plan = plan_story_to_scenes(
            story,
            scene_count=3,
            target_duration_seconds=45,
        )

        self.assertEqual(plan.planning_method, "deterministic")
        self.assertEqual(plan.scene_count, 3)
        self.assertEqual(
            "".join(scene.original_story_excerpt for scene in plan.scenes),
            story,
        )
        self.assertEqual(
            [scene.scene_number for scene in plan.scenes],
            [1, 2, 3],
        )
        self.assertEqual(plan.scenes[0].characters_present, ("Mira",))
        self.assertEqual(plan.scenes[1].characters_present, ())
        self.assertEqual(
            plan.scenes[1].continuity_character_ids,
            (plan.character_references[0].character_id,),
        )
        self.assertTrue(plan.scenes[1].character_attribution_uncertain)
        self.assertEqual(plan.scenes[2].characters_present, ("Mira",))
        self.assertEqual(plan.scenes[0].location, "the old house")
        self.assertEqual(plan.scenes[2].location, "the bridge")
        self.assertEqual(plan.scenes[1].dialogue, ("“Stay close!”",))
        self.assertEqual(
            sum(scene.planned_duration_seconds for scene in plan.scenes),
            Decimal("45.0"),
        )
        self.assertTrue(
            all(
                "Mira" in scene.image_generation_prompt
                for scene in plan.scenes
            )
        )

    def test_requested_count_can_exceed_sentence_count_and_duration_has_no_fixed_cap(self):
        story = (
            "At dawn, a traveler packed supplies, checked the map, "
            "and left for the mountain."
        )

        many_scenes = plan_story_to_scenes(story, scene_count=4)
        long_duration = plan_story_to_scenes(
            "A traveler packed a bag. The traveler began the journey.",
            scene_count=2,
            target_duration_seconds=7200,
        )

        self.assertEqual(many_scenes.scene_count, 4)
        self.assertEqual(
            "".join(scene.original_story_excerpt for scene in many_scenes.scenes),
            story,
        )
        self.assertEqual(long_duration.target_duration_seconds, Decimal("7200.0"))

    def test_default_scene_count_uses_paragraph_breaks(self):
        story = "First beat. Another detail.\n\nSecond beat."

        plan = plan_story_to_scenes(story)

        self.assertEqual(plan.scene_count, 2)
        self.assertEqual(
            "".join(scene.original_story_excerpt for scene in plan.scenes),
            story,
        )

    def test_character_registry_extracts_alias_description_and_relationship(self):
        story = (
            "Mira, also known as Star, was a young cartographer. "
            "Mira's brother Leo waved. Mira said, “Follow me!”"
        )

        plan = plan_story_to_scenes(story)
        mira = next(character for character in plan.character_references if character.name == "Mira")
        leo = next(character for character in plan.character_references if character.name == "Leo")

        self.assertEqual(mira.aliases, ("Star",))
        self.assertIn("a young cartographer", mira.descriptions)
        self.assertEqual(mira.relationships[0].character_id, leo.character_id)
        self.assertEqual(mira.relationships[0].relationship, "brother")
        self.assertTrue(
            any(
                item.speaker_character_id == mira.character_id
                and item.attribution == "explicit"
                for item in plan.scenes[0].dialogue_attributions
            )
        )
        self.assertEqual(
            plan.character_references,
            plan_story_to_scenes(story).character_references,
        )

    def test_locations_and_common_nouns_are_not_registered_as_characters(self):
        plan = plan_story_to_scenes(
            "Mira traveled to New York. The traveler entered the forest."
        )

        self.assertEqual(
            [character.name for character in plan.character_references],
            ["Mira"],
        )

    def test_location_and_atmosphere_are_carried_forward_as_context(self):
        plan = plan_story_to_scenes(
            "Mira entered the quiet forest.\n\nShe followed a path."
        )

        self.assertEqual(plan.scene_count, 2)
        self.assertEqual(plan.scenes[1].location, "the quiet forest")
        self.assertEqual(plan.scenes[1].location_source, "carried_forward")
        self.assertEqual(plan.scenes[1].atmosphere_cues, ("quiet",))
        self.assertIn("Carried-forward atmosphere cues: quiet", plan.scenes[1].visual_setting_and_atmosphere)

    def test_scene_transitions_carry_context_without_asserting_unknown_presence(self):
        story = (
            "Mira arrived in the forest at dawn. She found a path. "
            "Later, Mira entered the castle at night. She stopped."
        )

        plan = plan_story_to_scenes(story)

        self.assertEqual(plan.scene_count, 2)
        self.assertEqual(plan.scenes[0].location, "the forest")
        self.assertEqual(plan.scenes[0].time_context.casefold(), "at dawn")
        self.assertEqual(plan.scenes[1].location, "the castle")
        self.assertEqual(plan.scenes[1].time_context.casefold(), "at night")
        self.assertEqual(
            plan.scenes[1].transition_from_previous,
            "time_and_location_shift",
        )
        self.assertFalse(plan.scenes[1].characters_present == ())
        self.assertEqual(
            "".join(scene.original_story_excerpt for scene in plan.scenes),
            story,
        )

    def test_ambiguous_dialogue_attribution_is_reported_as_uncertain(self):
        plan = plan_story_to_scenes(
            "Mira and Leo reached the bridge. They whispered, “Wait.”"
        )

        attribution = plan.scenes[0].dialogue_attributions[0]

        self.assertEqual(attribution.attribution, "uncertain")
        self.assertIsNone(attribution.speaker_character_id)
        self.assertEqual(
            set(attribution.candidate_character_ids),
            {character.character_id for character in plan.character_references},
        )

    def test_dialogue_punctuation_does_not_create_an_unintended_scene(self):
        story = "Mira said, “Wait. What now?” She ran."

        plan = plan_story_to_scenes(story)

        self.assertEqual(plan.scene_count, 1)
        self.assertEqual(plan.scenes[0].dialogue, ("“Wait. What now?”",))
        self.assertEqual(plan.scenes[0].characters_present, ("Mira",))

    def test_duration_weights_reflect_scene_complexity(self):
        plan = plan_story_to_scenes(
            "Mira walked along the path.\n\nLater, Mira fought and escaped.",
            target_duration_seconds=100,
        )

        self.assertGreater(
            plan.scenes[1].planned_duration_seconds,
            plan.scenes[0].planned_duration_seconds,
        )
        self.assertEqual(
            sum(scene.planned_duration_seconds for scene in plan.scenes),
            Decimal("100.0"),
        )

    def test_unavailable_local_planner_uses_deterministic_fallback(self):
        class UnavailablePlanner:
            def is_available(self):
                return False

            def plan_story(self, _request):
                raise AssertionError("Unavailable planner must not be invoked.")

        plan = plan_story_to_scenes(
            "A story with one clear beat.",
            local_planner=UnavailablePlanner(),
        )

        self.assertEqual(plan.planning_method, "deterministic")

    def test_available_local_planner_can_return_the_shared_plan_schema(self):
        story = "A child found a star."

        class AvailablePlanner:
            def is_available(self):
                return True

            def plan_story(self, request):
                return StoryPlan(
                    story_text=request.story_text,
                    scene_count=1,
                    target_duration_seconds=Decimal("5"),
                    planning_method="local",
                    character_references=(),
                    scenes=(
                        PlannedScene(
                            scene_number=1,
                            title="A child found a star",
                            original_story_excerpt=request.story_text,
                            scene_description="A child found a star.",
                            characters_present=(),
                            location="Not explicitly stated",
                            visual_setting_and_atmosphere=(
                                "No explicit location is identified. "
                                "Atmosphere is not explicit; avoid adding unsupported details."
                            ),
                            suggested_narration=request.story_text,
                            dialogue=(),
                            image_generation_prompt="Faithful illustration.",
                            planned_duration_seconds=Decimal("5"),
                        ),
                    ),
                )

        plan = plan_story_to_scenes(
            story,
            scene_count=1,
            target_duration_seconds=5,
            local_planner=AvailablePlanner(),
        )

        self.assertEqual(plan.planning_method, "local")
        self.assertEqual(plan.scenes[0].original_story_excerpt, story)

    def test_local_planner_failure_is_not_silently_hidden_by_fallback(self):
        class FailingPlanner:
            def is_available(self):
                return True

            def plan_story(self, _request):
                raise RuntimeError("local model failed")

        with self.assertRaises(ScenePlanningBackendError):
            plan_story_to_scenes(
                "A story with one clear beat.",
                local_planner=FailingPlanner(),
            )

    def test_invalid_local_planner_output_falls_back_deterministically(self):
        class EmptyPlanner:
            def is_available(self):
                return True

            def plan_story(self, _request):
                return None

        plan = plan_story_to_scenes(
            "A story with one clear beat.",
            local_planner=EmptyPlanner(),
        )

        self.assertEqual(plan.planning_method, "deterministic")
        self.assertEqual(plan.fallback_reason, "invalid_local_output")

    def test_local_planner_unavailability_during_execution_falls_back(self):
        class DisappearingPlanner:
            def is_available(self):
                return True

            def plan_story(self, _request):
                raise LocalPlannerUnavailable()

        plan = plan_story_to_scenes(
            "A story with one clear beat.",
            local_planner=DisappearingPlanner(),
        )

        self.assertEqual(plan.planning_method, "deterministic")
        self.assertEqual(plan.fallback_reason, "local_planner_unavailable")

    def test_rejects_invalid_count_and_duration(self):
        with self.assertRaises(StoryPlanningInputError):
            plan_story_to_scenes("A short story.", scene_count=True)
        with self.assertRaises(StoryPlanningInputError):
            plan_story_to_scenes("A short story.", scene_count=20)
        with self.assertRaises(StoryPlanningInputError):
            plan_story_to_scenes(
                "A short story.",
                target_duration_seconds=float("inf"),
            )


if __name__ == "__main__":
    unittest.main()
