from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import Quiz, TrainingModule, TrainingModuleCompletion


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
        self.assertContains(response, 'beforeunload')

    def test_no_warning_once_completed(self):
        TrainingModuleCompletion.objects.create(training_module=self.module, user=self.user)
        response = self.client.get(self.url)
        self.assertFalse(response.context['needs_completion'])
        self.assertNotContains(response, 'beforeunload')
