#!/usr/bin/env python3
"""
Historical Map Coastline Upscaler (Coastal Slivers Snapper)

Snaps low-resolution historical map boundaries to modern, high-resolution 
coastlines (such as Natural Earth 10m) without distorting historical inland borders.

How it works:
1. Calculates unified modern high-resolution land footprint.
2. Identifies missing coastal slivers and islands (difference between modern land and historical map).
3. Snaps each coastal sliver to the nearest historical country (sjoin_nearest) with deduplication.
4. Dissolves slivers into historical country geometries.
5. Sanitizes degenerate geometries and outputs clean, high-fidelity GeoJSON.
"""

import os
import sys
import argparse
import warnings
import numpy as np
import pandas as pd
import geopandas as gpd
from shapely.ops import unary_union
from shapely.geometry import Polygon, MultiPolygon, box
from shapely import make_valid


def _strip_degenerate_holes(poly):
    """Removes zero-area interior rings left behind by make_valid()."""
    if not poly.interiors:
        return poly
    holes = [ring for ring in poly.interiors if Polygon(ring).area > 1e-12]
    if len(holes) == len(poly.interiors):
        return poly
    return Polygon(poly.exterior, holes)


def sanitize_polygons(geom):
    """Ensures geometries are valid and strictly Polygon or MultiPolygon."""
    if geom is None or geom.is_empty:
        return None
    if not geom.is_valid:
        geom = make_valid(geom)
        if geom.is_empty:
            return None
    if geom.geom_type == 'GeometryCollection':
        polys = [
            g for g in geom.geoms 
            if g.geom_type in ['Polygon', 'MultiPolygon'] and not g.is_empty and g.area > 1e-7
        ]
        if not polys:
            return None
        geom = unary_union(polys)
    if geom.geom_type == 'Polygon':
        geom = _strip_degenerate_holes(geom)
        return geom if geom.area > 1e-7 else None
    if geom.geom_type == 'MultiPolygon':
        parts = [
            _strip_degenerate_holes(p)
            for p in geom.geoms
            if not p.is_empty and p.area > 1e-7
        ]
        parts = [p for p in parts if not p.is_empty and p.area > 1e-7]
        if not parts:
            return None
        return MultiPolygon(parts)
    return None


def clean_target_geom(geom):
    """Cleans degenerate artifacts and zero-area geometries."""
    if geom is None or geom.is_empty:
        return None
    if geom.geom_type == 'Polygon':
        return geom if geom.area > 1e-7 else None
    elif geom.geom_type == 'MultiPolygon':
        valid = [p for p in geom.geoms if not p.is_empty and p.area > 1e-7]
        if not valid:
            return None
        return MultiPolygon(valid)
    elif geom.geom_type == 'GeometryCollection':
        valid = [
            p for p in geom.geoms 
            if p.geom_type in ['Polygon', 'MultiPolygon'] and not p.is_empty and p.area > 1e-7
        ]
        if not valid:
            return None
        return unary_union(valid)
    return None


def split_slivers_by_grid(slivers_gdf, cell_size=1.0):
    """Splits long, connected slivers into small grid cells.

    A single connected coastal sliver can stretch across thousands of kilometres
    (e.g. the Arctic coast). Assigning it wholesale to the nearest country creates
    implausible territories. Splitting into cells lets each segment be claimed by
    the country that is actually nearest to it.
    """
    if slivers_gdf.empty:
        return slivers_gdf

    minx, miny, maxx, maxy = slivers_gdf.total_bounds
    xs = np.arange(minx, maxx, cell_size)
    ys = np.arange(miny, maxy, cell_size)
    cells = [box(x, y, x + cell_size, y + cell_size) for x in xs for y in ys]
    grid = gpd.GeoDataFrame(geometry=cells, crs=slivers_gdf.crs)

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        split = gpd.overlay(slivers_gdf, grid, how="intersection")

    return split[split.geometry.notnull() & ~split.geometry.is_empty].reset_index(drop=True)


def enhance_coastlines_with_slivers(target_gdf, land_gdf, max_sliver_distance=None):
    """Snaps low-res polygons to high-res coastlines without overlapping inland borders.

    Args:
        target_gdf: Historical polygons to refine.
        land_gdf: High-resolution reference land polygons.
        max_sliver_distance: Optional maximum distance in degrees from existing
            historical territory for a missing-land sliver to be claimed. This is
            useful for sparse historical snapshots (e.g. 1519) where large parts of
            the world are unmapped and would otherwise be assigned wholesale to the
            nearest country. When None (default), all missing land is filled.
    """
    print("  -> Cleaning input geometries...")
    target_gdf['geometry'] = target_gdf.geometry.apply(clean_target_geom)
    target_gdf = target_gdf[target_gdf.geometry.notnull() & ~target_gdf.geometry.is_empty].reset_index(drop=True)
    target_gdf['geometry'] = target_gdf.geometry.buffer(0)

    # Assign unique tracking ID to each territory
    target_gdf['_country_id'] = range(len(target_gdf))
    
    # 1. Dissolve reference land into a single unified land footprint
    print("  -> Calculating unified reference land footprint...")
    try:
        ref_land_union = land_gdf.geometry.buffer(0).union_all()
    except AttributeError:
        ref_land_union = land_gdf.geometry.buffer(0).unary_union
    ref_land_gdf = gpd.GeoDataFrame(geometry=[ref_land_union], crs=target_gdf.crs)

    # 2. Dissolve the historical map into a single footprint
    print("  -> Calculating historical footprint...")
    hist_land = target_gdf.dissolve()
    
    # 3. Find missing coastal slivers against the reference land
    print("  -> Identifying missing coastal slivers (difference)...")
    missing_land = gpd.overlay(ref_land_gdf, hist_land, how='difference')

    # Optionally restrict slivers to a corridor around mapped historical territory.
    # This prevents sparse snapshots from absorbing whole unmapped continents.
    if max_sliver_distance is not None and not missing_land.empty:
        print(f"  -> Restricting slivers to {max_sliver_distance}° of historical territory...")
        try:
            hist_union = hist_land.geometry.union_all()
        except AttributeError:
            hist_union = hist_land.geometry.unary_union
        near_hist = hist_union.buffer(max_sliver_distance)
        missing_land = missing_land.copy()
        missing_land['geometry'] = missing_land.geometry.intersection(near_hist)
        missing_land = missing_land[
            missing_land.geometry.notnull() & ~missing_land.geometry.is_empty
        ].reset_index(drop=True)

    # Explode into individual island / coastal sliver polygons
    print("  -> Processing individual slivers...")
    missing_slivers = missing_land.explode(index_parts=False).reset_index(drop=True)
    missing_slivers = missing_slivers[missing_slivers.geometry.area > 1e-7].reset_index(drop=True)

    # In sparse mode, split long slivers so no single country can absorb an
    # entire continent just because it is nearest to one end of it.
    if max_sliver_distance is not None and not missing_slivers.empty:
        print("  -> Splitting long slivers into grid cells...")
        missing_slivers = split_slivers_by_grid(missing_slivers, cell_size=1.0)
        missing_slivers = missing_slivers[missing_slivers.geometry.area > 1e-7].reset_index(drop=True)

    # 4. Assign each sliver to the nearest historical country
    print("  -> Snapping slivers to nearest countries (sjoin_nearest)...")
    slivers_with_country = gpd.sjoin_nearest(missing_slivers, target_gdf, how='left')
    
    # Deduplicate slivers so no sliver belongs to multiple countries
    slivers_with_country = slivers_with_country[~slivers_with_country.index.duplicated(keep='first')]

    cols_to_keep = list(target_gdf.columns)
    slivers_clean = slivers_with_country[cols_to_keep]
    
    # 5. Merge slivers with original countries
    print("  -> Merging geometry...")
    combined = pd.concat([target_gdf, slivers_clean])
    
    # Dissolve by unique country ID so internal historical borders are strictly preserved
    combined_dissolved = combined.dissolve(by='_country_id').reset_index(drop=True)
    
    if '_country_id' in combined_dissolved.columns:
        combined_dissolved = combined_dissolved.drop(columns=['_country_id'])
    
    # 6. Final trim against reference coastlines
    print("  -> Performing final trim against reference coastlines...")
    final_gdf = gpd.clip(combined_dissolved, ref_land_gdf)
    
    # 7. Final geometry sanitization
    final_gdf['geometry'] = final_gdf.geometry.apply(sanitize_polygons)
    final_gdf = final_gdf[final_gdf.geometry.notnull() & ~final_gdf.geometry.is_empty].reset_index(drop=True)

    return final_gdf


def upscale_map(input_file, output_file, reference_file, max_sliver_distance=None):
    print(f"\n==========================================")
    print(f"🗺️  Historical Map Coastline Upscaler")
    print(f"==========================================")
    print(f"Input:     {input_file}")
    print(f"Reference: {reference_file}")
    print(f"Output:    {output_file}")

    if not os.path.exists(input_file):
        print(f"❌ Error: Input file not found: {input_file}")
        sys.exit(1)
        
    if not os.path.exists(reference_file):
        print(f"❌ Error: Reference file not found: {reference_file}")
        sys.exit(1)

    print("\nLoading datasets...")
    target_gdf = gpd.read_file(input_file)
    land_gdf = gpd.read_file(reference_file)
    print(f"  Target features:    {len(target_gdf)}")
    print(f"  Reference features: {len(land_gdf)}")

    # Ensure CRS matches
    if target_gdf.crs is None:
        print("  Target CRS missing, assuming EPSG:4326")
        target_gdf.set_crs('EPSG:4326', inplace=True)
    if land_gdf.crs is None:
        print("  Reference CRS missing, assuming EPSG:4326")
        land_gdf.set_crs('EPSG:4326', inplace=True)
        
    if target_gdf.crs != land_gdf.crs:
        print(f"  Aligning CRS to {land_gdf.crs}...")
        target_gdf = target_gdf.to_crs(land_gdf.crs)

    print("\nRunning Coastal Slivers Snapping...")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        cleaned_gdf = enhance_coastlines_with_slivers(
            target_gdf, land_gdf, max_sliver_distance=max_sliver_distance
        )

    # Ensure parent output directory exists
    out_dir = os.path.dirname(output_file)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    print(f"\nSaving upscaled GeoJSON to: {output_file}...")
    cleaned_gdf.to_file(output_file, driver='GeoJSON')
    
    in_size = os.path.getsize(input_file) / (1024 * 1024)
    out_size = os.path.getsize(output_file) / (1024 * 1024)
    print(f"✅ Success!")
    print(f"  Input file size:  {in_size:.2f} MB")
    print(f"  Output file size: {out_size:.2f} MB")
    print(f"==========================================\n")


def main():
    parser = argparse.ArgumentParser(
        description="Upscale historical GeoJSON coastlines using high-resolution reference land (Coastal Slivers Snapper)."
    )
    parser.add_argument("-i", "--input", required=True, help="Path to input raw historical GeoJSON")
    parser.add_argument("-o", "--output", required=True, help="Path to output upscaled GeoJSON")
    parser.add_argument("-r", "--reference", required=True, help="Path to high-resolution reference land/coastlines (GeoJSON or Shapefile, e.g. Natural Earth 10m)")
    parser.add_argument(
        "--max-sliver-distance",
        type=float,
        default=None,
        help="Only claim missing land within this many degrees of mapped territory (for sparse snapshots)",
    )

    args = parser.parse_args()
    upscale_map(args.input, args.output, args.reference, max_sliver_distance=args.max_sliver_distance)


if __name__ == "__main__":
    main()
