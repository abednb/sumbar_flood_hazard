// ==============================================================================
// Google Earth Engine Code Editor Fallback Script (https://code.earthengine.google.com)
// ==============================================================================
// Use this ONLY if `earthengine authenticate` is blocked by your Google account policy.
//
// Exports 8 full UTC days (2025-11-22 00:00 UTC to 2025-11-29 23:30 UTC = 192 hourly bands)
// of NASA GPM IMERG V07 calibrated precipitation (mm/hr) at native 0.1 deg resolution
// across Sumatera (95.0E..104.6E, -3.5S..5.8N; 96 x 93 pixels, ~6.8 MB total).
//
// After downloading the GeoTIFF, save it into:
//   D:\Project\sumbar_flood_hazard\data\rainfall_Senyar\raw_gpm\gpm_imerg_v07_sumatera_20251122_20251129_utc_hourly.tif
// ==============================================================================

var startDate = ee.Date('2025-11-22T00:00:00Z');
var nDays = 8; // 2025-11-22 .. 2025-11-29 UTC (192 hours)
var nHours = nDays * 24;

var col = ee.ImageCollection('NASA/GPM_L3/IMERG_V07').select('precipitation');

print('Half-hourly GPM frames found (expected 384):',
      col.filterDate(startDate, startDate.advance(nDays, 'day')).size());

// Aggregate each 1-hour UTC window [t, t+1h) from its two 30-min frames (mm/hr mean)
var hourList = ee.List.sequence(0, nHours - 1);
var hourlyImages = hourList.map(function(h) {
  var t0 = startDate.advance(h, 'hour');
  var t1 = t0.advance(1, 'hour');
  var label = ee.String('h_').cat(t0.format('YYYYMMdd_HH'));
  return col.filterDate(t0, t1).mean().unmask(0).toFloat().rename(label);
});

var stack192 = ee.ImageCollection.fromImages(hourlyImages).toBands();

// Clean band names from "0_h_20251122_00" -> "h_20251122_00"
var cleanNames = hourList.map(function(h) {
  var t0 = startDate.advance(h, 'hour');
  return ee.String('h_').cat(t0.format('YYYYMMdd_HH'));
});
stack192 = stack192.rename(cleanNames);

// Native 0.1 deg GPM pixel grid covering Aceh, Sumut, Sumbar, and Mentawai
// Exact affine transform: scaleX=0.1, translateX=95.0, scaleY=-0.1, translateY=5.8, 96x93 px
var region = ee.Geometry.Rectangle([95.0, -3.5, 104.6, 5.8], null, false);
var crsTransform = [0.1, 0, 95.0, 0, -0.1, 5.8];

// Quick visual preview of total 8-day Siklon Senyar rainfall (mm)
var total8d = stack192.reduce(ee.Reducer.sum());
Map.setCenter(100.2, -0.2, 6);
Map.addLayer(total8d.clip(region), {min: 50, max: 700, palette: ['#ffffcc','#a1dab4','#41b6c4','#2c7fb8','#253494','#800026']}, 'Siklon Senyar 8-Day Total (mm)');

// Option 1: Direct instant download link printed in Console (tiny ~6.8 MB file!)
var downloadUrl = stack192.getDownloadURL({
  name: 'gpm_imerg_v07_sumatera_20251122_20251129_utc_hourly',
  crs: 'EPSG:4326',
  crs_transform: crsTransform,
  dimensions: '96x93',
  format: 'GEO_TIFF'
});
print('Direct GeoTIFF Download Link (click to download):', downloadUrl);

// Option 2: Export to Google Drive (click RUN in Tasks tab if Option 1 times out)
Export.image.toDrive({
  image: stack192,
  description: 'gpm_imerg_v07_sumatera_20251122_20251129_utc_hourly',
  folder: 'rainfall_Senyar',
  fileNamePrefix: 'gpm_imerg_v07_sumatera_20251122_20251129_utc_hourly',
  crs: 'EPSG:4326',
  crsTransform: crsTransform,
  dimensions: '96x93',
  fileFormat: 'GeoTIFF'
});
