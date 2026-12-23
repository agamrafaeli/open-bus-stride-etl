import click


@click.group()
def siri():
    """Handle processing of SIRI data"""
    pass


@siri.command()
@click.option('--min-date', help='Date string (%Y-%m-%d) specifying the min date to process. Defaults to today minus num_days if not provided.')
@click.option('--max-date', help='Date string (%Y-%m-%d) specifying the max date to process. Defaults to today if not provided.')
@click.option('--num-days', default=4, show_default=True, help='min_date defaults to today minus num_days if not provided')
def add_ride_durations(**kwargs):
    """add duration of rides based on vehicle locations to siri_ride table"""
    from .add_ride_durations import main
    main(**kwargs)


@siri.command()
@click.option('--min-date', help='Date string (%Y-%m-%d) specifying the min date to process. Defaults to today minus num_days if not provided.')
@click.option('--max-date', help='Date string (%Y-%m-%d) specifying the max date to process. Defaults to today if not provided.')
@click.option('--num-days', default=1, show_default=True, help='min_date defaults to today minus num_days if not provided')
def update_ride_stops_gtfs(**kwargs):
    """update siri_ride_stop table with the related gtfs_stop data"""
    from .update_ride_stops_gtfs import main
    main(**kwargs)


@siri.command()
@click.option('--min-date', help='Date string (%Y-%m-%d) specifying the min date to process. Defaults to today minus num_days if not provided.')
@click.option('--max-date', help='Date string (%Y-%m-%d) specifying the max date to process. Defaults to today if not provided.')
@click.option('--num-days', default=1, show_default=True, help='min_date defaults to today minus num_days if not provided')
def update_ride_stops_vehicle_locations(**kwargs):
    """update ride_stops with vehicle_location nearest each stop by gtfs lon/lat"""
    from .update_ride_stops_vehicle_locations import main
    main(**kwargs)


@siri.command()
@click.option('--min-date', help='Date string (%Y-%m-%d) specifying the min date to process. Defaults to today minus num_days if not provided.')
@click.option('--max-date', help='Date string (%Y-%m-%d) specifying the max date to process. Defaults to today if not provided.')
@click.option('--num-days', default=1, show_default=True, help='min_date defaults to today minus num_days if not provided')
def update_rides_gtfs(**kwargs):
    """Update siri rides data with related gtfs data"""
    from .update_rides_gtfs import main
    main(**kwargs)


@siri.command()
def storage_backup_cleanup():
    """Backup and cleanup SIRI storage"""
    from .storage_backup_cleanup import main
    main()


@siri.command()
@click.option('--service-date', type=click.DateTime(formats=['%Y-%m-%d']), required=True)
@click.option('--operator-ref', type=click.IntRange(min=1), required=True)
@click.option('--line-ref', type=click.IntRange(min=1))
@click.option('--output', type=click.Path(dir_okay=False), required=True)
@click.option('--replay', type=click.Path(exists=True, dir_okay=False))
@click.option('--trip-id-to-date', type=click.Path(exists=True, dir_okay=False), help='Same-date official TripIdToDate CSV or zip.')
@click.option('--mapping-feed-date', help='Caller-attested capture date YYYY-MM-DD; required with mapping file.')
@click.option('--max-plans', type=click.IntRange(min=1, max=20000), default=2000, show_default=True)
@click.option('--max-reports', type=click.IntRange(min=1, max=50000), default=10000, show_default=True)
@click.option('--fix-limit', type=click.IntRange(min=2, max=10000), default=2000, show_default=True)
def ride_quality(service_date, **kwargs):
    """Measure one operator/service-day's planned-trip evidence, read-only."""
    from .ride_quality_cli import run
    try:
        run(service_date=service_date.date().isoformat(), **kwargs)
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc))
