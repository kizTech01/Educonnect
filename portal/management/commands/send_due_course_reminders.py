import json

from django.core.management.base import BaseCommand

from portal.examination_services import dispatch_due_exam_reminders
from portal.services import dispatch_due_course_reminders


class Command(BaseCommand):
    help = "Send due class reminders and examination reminders scheduled for the next processing window."

    def handle(self, *args, **options):
        summary = {
            "course_reminders": dispatch_due_course_reminders(),
            "exam_reminders": dispatch_due_exam_reminders(),
        }
        self.stdout.write(self.style.SUCCESS(
            f"Reminder execution: {json.dumps(summary, sort_keys=True)}"
        ))
