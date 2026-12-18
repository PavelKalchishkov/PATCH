from django.urls import path

from damages import map_data, statistics, views, zones

app_name = "damages"

urlpatterns = [
    path("zone-editor/", zones.zone_editor, name="zone_editor"),
    path("zone-editor/save/", zones.save_zone, name="save_zone"),
    path("zone-editor/<int:zone_id>/contents/", zones.zone_contents, name="zone_contents"),
    path("zone-editor/<int:zone_id>/delete/", zones.delete_zone, name="delete_zone"),
    path("zones.geojson", zones.zones_geojson, name="zones_geojson"),
    path("map/heat/", statistics.heatmap, name="heatmap"),
    path("map/heat/streets.geojson", statistics.heatmap_streets, name="heatmap_streets"),
    path("statistics/", statistics.zones, name="statistics"),
    path("statistics/<int:zone_id>/", statistics.zone, name="stat_zone"),
    path("statistics/<int:zone_id>/streets/<int:street_id>/", statistics.street, name="stat_street"),
    path("statistics/<int:zone_id>/without-street/", statistics.street, name="stat_without_street"),
    path("map/", views.public_map, name="map"),
    path("map.geojson", map_data.map_geojson, name="map_geojson"),
    path("map/reports.json", map_data.report_list, name="map_reports"),
    path("map/<uuid:report_id>/", views.public_report, name="public_report"),
    path("map/<uuid:report_id>/photo/", views.public_photo, name="public_photo"),
    path("register/", views.public_register, name="register"),
    path("catalog/", views.catalog_list, name="catalog"),
    path("catalog/price-list/", views.price_source, name="price_source"),
    path("<uuid:detection_id>/priority/", views.override_priority, name="override_priority"),
]
