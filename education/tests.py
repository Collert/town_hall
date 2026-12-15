from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import Quiz, TrainingLesson, TrainingModule, TrainingModuleCompletion


class QuizResultsLeaveWarningTests(TestCase):
    """Passing the last quiz warns before leaving until "Complete Module" is pressed."""

    def setUp(self):
        self.user = User.objects.create_user('vol', password='pw')
        self.module = TrainingModule.objects.create(title='Safety', description='d', icon='school', published=True)
        self.quiz = Quiz.objects.create(training_module=self.module, title='Final')
        self.quiz.completed_by.add(self.user)
        self.client.force_login(self.user)
        session = self.client.session
        session[f'quiz_results_{self.quiz.id}'] = {
            'results': [], 'correct_count': 1, 'total': 1, 'score': 100, 'passed': True,
        }
        session.save()
        self.url = reverse('quiz_results', kwargs={'module_id': self.module.id, 'quiz_id': self.quiz.id})

    def test_warns_when_module_not_yet_completed(self):
        response = self.client.get(self.url)
        self.assertTrue(response.context['needs_completion'])
        self.assertContains(response, 'id="complete-module-btn"')
        self.assertContains(response, 'data-guard="armed"')
        self.assertContains(response, 'complete_module_guard.js')

    def test_no_warning_once_completed(self):
        TrainingModuleCompletion.objects.create(training_module=self.module, user=self.user)
        response = self.client.get(self.url)
        self.assertFalse(response.context['needs_completion'])
        self.assertNotContains(response, 'data-guard')
        self.assertNotContains(response, 'complete_module_guard.js')


class LastLessonLeaveWarningTests(TestCase):
    """A module that ends on a lesson warns once everything is done."""

    def setUp(self):
        self.user = User.objects.create_user('vol', password='pw')
        self.module = TrainingModule.objects.create(title='Safety', description='d', icon='school', published=True)
        self.first = TrainingLesson.objects.create(training_module=self.module, title='One', content='x', order=1)
        self.last = TrainingLesson.objects.create(training_module=self.module, title='Two', content='x', order=2)
        self.client.force_login(self.user)

    def get(self, lesson):
        return self.client.get(reverse('lesson_detail', kwargs={'module_id': self.module.id, 'lesson_id': lesson.id}))

    def test_arms_after_lesson_when_it_is_the_only_thing_left(self):
        self.first.completed_by.add(self.user)
        response = self.get(self.last)
        self.assertEqual(response.context['completion_guard'], 'after-lesson')
        self.assertContains(response, 'data-guard="after-lesson"')

    def test_armed_when_everything_is_already_done(self):
        self.first.completed_by.add(self.user)
        self.last.completed_by.add(self.user)
        self.assertContains(self.get(self.last), 'data-guard="armed"')

    def test_no_warning_while_other_units_are_unfinished(self):
        self.assertEqual(self.get(self.last).context['completion_guard'], '')

    def test_no_warning_on_earlier_lessons_or_once_completed(self):
        self.first.completed_by.add(self.user)
        self.last.completed_by.add(self.user)
        self.assertEqual(self.get(self.first).context['completion_guard'], '')
        TrainingModuleCompletion.objects.create(training_module=self.module, user=self.user)
        response = self.get(self.last)
        self.assertEqual(response.context['completion_guard'], '')
        self.assertNotContains(response, 'complete_module_guard.js')
