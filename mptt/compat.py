def cached_field_value(instance, attr):
    """
    The cached related object of the relation ``attr`` of ``instance``, or
    ``None`` if it isn't loaded. Never queries.
    """
    field = instance._meta.get_field(attr)
    if field.is_cached(instance):
        return field.get_cached_value(instance)
    return None
