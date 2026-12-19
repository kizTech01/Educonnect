from django.db import migrations


def move_legacy_course_gateway_keys(apps, schema_editor):
    """Carry existing paid-course Paystack keys into each department's gateway."""
    db_alias = schema_editor.connection.alias
    Department = apps.get_model("portal", "Department")
    DepartmentPaymentGateway = apps.get_model("portal", "DepartmentPaymentGateway")
    DepartmentCoursePaymentGateway = apps.get_model("portal", "DepartmentCoursePaymentGateway")
    CoursePaymentGateway = apps.get_model("portal", "CoursePaymentGateway")

    for department in Department._base_manager.using(db_alias).all().iterator():
        target = DepartmentPaymentGateway._base_manager.using(db_alias).filter(
            department_id=department.pk,
        ).first()
        if target and (target.paystack_public_key or target.paystack_secret_key):
            continue

        source = DepartmentCoursePaymentGateway._base_manager.using(db_alias).filter(
            department_id=department.pk,
        ).first()
        if not (source and source.paystack_public_key and source.paystack_secret_key):
            source = CoursePaymentGateway._base_manager.using(db_alias).filter(
                institution_id=department.institution_id,
                slug="courses",
            ).first()
            if not (source and source.paystack_public_key and source.paystack_secret_key):
                source = CoursePaymentGateway._base_manager.using(db_alias).filter(
                    institution__isnull=True,
                    slug="courses",
                ).order_by("-updated_at", "-pk").first()

        if not (source and source.paystack_public_key and source.paystack_secret_key):
            continue
        if target is None:
            target = DepartmentPaymentGateway._base_manager.using(db_alias).create(
                institution_id=department.institution_id,
                department_id=department.pk,
            )
        target.paystack_public_key = source.paystack_public_key
        target.paystack_secret_key = source.paystack_secret_key
        target.save(update_fields=["paystack_public_key", "paystack_secret_key", "updated_at"])


def rename_departmental_association(apps, schema_editor):
    DepartmentalAssociation = apps.get_model("portal", "DepartmentalAssociation")
    DepartmentalAssociation._base_manager.using(schema_editor.connection.alias).filter(
        department__isnull=True,
        code="departmental_fee",
    ).update(name="Departmental Association")


def restore_departmental_fee_name(apps, schema_editor):
    DepartmentalAssociation = apps.get_model("portal", "DepartmentalAssociation")
    DepartmentalAssociation._base_manager.using(schema_editor.connection.alias).filter(
        department__isnull=True,
        code="departmental_fee",
    ).update(name="Departmental Fee")


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0079_remove_projectsubmissiondeadline_uniq_proj_deadline_scope_and_more"),
    ]

    operations = [
        migrations.RunPython(move_legacy_course_gateway_keys, migrations.RunPython.noop),
        migrations.RunPython(rename_departmental_association, restore_departmental_fee_name),
    ]
