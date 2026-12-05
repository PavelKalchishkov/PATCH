from django.urls import path

from damages import statistics, views

app_name = "damages"

urlpatterns = [
    path("district-editor/", views.district_editor, name="district_editor"),
    path("map/heat/", statistics.heatmap, name="heatmap"),
    path("statistics/", statistics.districts, name="statistics"),
    path("statistics/<int:district_id>/", statistics.district, name="stat_district"),
    path("statistics/<int:district_id>/streets/<int:street_id>/", statistics.street, name="stat_street"),
    path("statistics/<int:district_id>/without-street/", statistics.street, name="stat_without_street"),
    path("map/", views.public_map, name="map"),
    path("map.geojson", views.map_geojson, name="map_geojson"),
    path("register/", views.public_register, name="register"),
    path("catalog/", views.catalog_list, name="catalog"),
    path("<uuid:detection_id>/priority/", views.override_priority, name="override_priority"),
]
