using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Text;
using HipHopFile;
using IndustrialPark;
using SharpDX;

namespace BfbbConvert
{
    /// <summary>
    /// One archive per process, one JSON object on stdout.
    ///
    /// One process per archive is deliberate: OpenFile falls back to blocking dialogs
    /// when it cannot detect the platform or the game (ArchiveEditorFunctions.cs:179,
    /// :183), and Save() reports failure by showing one (:313). With those suppressed,
    /// a bad archive still cannot outlive its own process.
    /// </summary>
    internal static class Program
    {
        private const int ExitOk = 0;
        private const int ExitArchiveFailed = 1;
        private const int ExitFatal = 2;

        private static int Main(string[] args)
        {
            string inPath = null;
            string outPath = null;
            string rwtxDir = null;
            bool dryRun = false;

            for (int i = 0; i < args.Length; i++)
            {
                switch (args[i])
                {
                    case "--in":
                        if (++i >= args.Length) { Console.Error.WriteLine("--in needs a value"); return ExitFatal; }
                        inPath = args[i];
                        break;
                    case "--out":
                        if (++i >= args.Length) { Console.Error.WriteLine("--out needs a value"); return ExitFatal; }
                        outPath = args[i];
                        break;
                    case "--rwtx":
                        if (++i >= args.Length) { Console.Error.WriteLine("--rwtx needs a value"); return ExitFatal; }
                        rwtxDir = args[i];
                        break;
                    case "--dry-run":
                        dryRun = true;
                        break;
                    default:
                        Console.Error.WriteLine("unknown argument: " + args[i]);
                        return ExitFatal;
                }
            }

            if (string.IsNullOrEmpty(inPath) || string.IsNullOrEmpty(outPath))
            {
                Console.Error.WriteLine("usage: bfbbconvert --in <archive> --out <archive> "
                                        + "[--rwtx <dir>] [--dry-run]");
                return ExitFatal;
            }

            // Without this, every MessageBox.Show is an invisible modal that never
            // returns: a hang, not a warning.
            IndustrialPark.MessageBox.Suppress = true;
            InitRendererGeometry();

            var timer = Stopwatch.StartNew();
            var fields = new List<string>();
            string error = null;

            try
            {
                var archive = new HeadlessArchive
                {
                    standalone = true,
                    SkipTextureDisplay = true,
                    LegacySave = true
                };

                if (rwtxDir != null)
                    LoadRwtxOverrides(rwtxDir, inPath, archive);

                // OpenFile detects the source platform, game and endianness from the
                // file itself (:166-185). The target is set afterwards, so the payload
                // is parsed Big-endian and written Little-endian.
                archive.OpenFile(inPath, false, Platform.Unknown);

                archive.platform = Platform.Xbox;
                archive.game = Game.BFBB;
                archive.SetXboxHeader();
                archive.CollectLeftover();
                archive.CheckBuildable();

                int count = archive.AssetCount;
                fields.Add("\"assets_in\":" + count);
                fields.Add("\"assets_out\":" + count);
                // rwtx_overrides counts the --rwtx transcodes substituted into this
                // archive; hport checks it against the rows it emitted. Leftover counts
                // the unconvertible assets that remain - no retail twin is ever
                // substituted for one.
                fields.Add("\"rwtx_overrides\":" + archive.Substituted.Count);
                fields.Add("\"leftover_occurrences\":" + archive.Leftover.Count);
                fields.Add("\"leftover\":" + JsonArray(archive.Leftover));
                fields.Add("\"generic\":" + JsonArray(archive.Generic));
                fields.Add("\"parse_errors\":" + JsonArray(archive.ParseErrors));
                fields.Add("\"build_errors\":" + JsonArray(archive.BuildErrors));
                if (archive.FirstTrace != null)
                    fields.Add("\"trace\":\"" + Json(archive.FirstTrace) + "\"");

                if (dryRun)
                {
                    fields.Add("\"out_bytes\":null");
                }
                else
                {
                    // Save() reports a failed write by showing a dialog (:313), and that
                    // dialog is suppressed here - so silence is not success. Clearing
                    // LastMessage first matters: OpenFile also shows dialogs (which the
                    // suppression captures), and a stale one would fail an archive that
                    // converted. After Save(), a non-null LastMessage is the failure.
                    IndustrialPark.MessageBox.LastMessage = null;
                    archive.Save(outPath);
                    if (IndustrialPark.MessageBox.LastMessage != null)
                        throw new IOException("Save() failed: "
                            + IndustrialPark.MessageBox.LastMessage);

                    // Second net, and the reason the dialog alone is not enough: ToBytes()
                    // can succeed while File.WriteAllBytes dies on a full disk, leaving a
                    // short but non-empty file behind - which would otherwise be read back
                    // as success and cached fresh forever.
                    var info = new FileInfo(outPath);
                    if (!info.Exists || info.Length == 0)
                        throw new IOException("Save() produced no output");
                    fields.Add("\"out_bytes\":" + info.Length);
                }
            }
            catch (Exception ex)
            {
                error = ex.GetType().Name + ": " + ex.Message;
                fields.Add("\"fatal_trace\":\"" + Json(ex.ToString()) + "\"");
            }

            fields.Insert(0, "\"status\":\"" + (error == null ? "ok" : "failed") + "\"");
            if (error != null)
                fields.Insert(1, "\"error\":\"" + Json(error) + "\"");
            fields.Add("\"in\":\"" + Json(inPath) + "\"");
            fields.Add("\"dry_run\":" + (dryRun ? "true" : "false"));
            fields.Add("\"duration_ms\":" + timer.ElapsedMilliseconds);

            Console.Out.WriteLine("{" + string.Join(",", fields) + "}");
            Console.Out.Flush();
            return error == null ? ExitOk : ExitArchiveFailed;
        }

        /// <summary>Load the `hport rwtx --emit` index for this archive only.
        ///
        /// index.tsv is "mod_rel \t pair \t payload", with rel relative to MOD_ROOT
        /// and mod_rel written with forward slashes. The driver is handed --in as an
        /// absolute path, so a row belongs to this archive when the normalized path
        /// ends in "/" + mod_rel - the separator is part of the test, or b1/b101.HOP
        /// would claim xb1/b101.HOP.
        ///
        /// A missing index is an error rather than a silent no-op: silently converting
        /// without the overrides produces a tree that looks converted and is not, which
        /// is the failure mode this pipeline exists to avoid.
        ///
        /// An index with no row for this archive is NOT an error - a .HIP carries no
        /// RWTX at all, and so do the mod archives whose textures are already
        /// Xbox-shaped. The count is reported as rwtx_overrides instead, and hport
        /// compares it against the index it handed over; that check has no false
        /// positives and still catches a stale or mis-targeted emit.</summary>
        private static void LoadRwtxOverrides(string dir, string inPath, HeadlessArchive archive)
        {
            string index = Path.Combine(dir, "index.tsv");
            if (!File.Exists(index))
                throw new FileNotFoundException("--rwtx has no index.tsv: " + index);

            string normalized = inPath.Replace('\\', '/');
            foreach (string line in File.ReadLines(index))
            {
                string[] parts = line.Split('\t');
                if (parts.Length != 3 || parts[0] == "mod_rel")
                    continue;
                if (!normalized.EndsWith("/" + parts[0], StringComparison.Ordinal))
                    continue;
                archive.RwtxOverrides[parts[1]] =
                    File.ReadAllBytes(Path.Combine(dir, parts[2]));
            }

        }

        /// <summary>SharpRenderer's static placeholder geometry is built by its device
        /// setup, which headless never runs. Asset classes read those fields directly to
        /// size a bounding box (EntityAsset.cs:285, AssetCAM.cs:318, AssetMRKR.cs:74) and
        /// each one names a different field, so while they are null every asset of that
        /// kind throws in its constructor. A bounding box is render metadata and is never
        /// serialized, so a stand-in unit cube is the honest value - the exact shape does
        /// not reach the output. One pass covers every such field, present or future,
        /// instead of a guard at each site.
        ///
        /// The six List&lt;Models.Triangle&gt; fields are the same problem in a different
        /// dress: they are the triangleSource of every Dyna type (DynaPointer.cs:88 and its
        /// neighbours), and RenderableDynaBase.CreateBoundingBox() dereferences it at :65
        /// with no null guard - so a null cubeTriangles throws in the constructor and the
        /// asset falls back to raw GameCube bytes. They get an empty list, not a shape:
        /// that is what the vendor's own headless precedent does (ArchiveEditor.cs:21-32),
        /// and an empty list ends the NRE without claiming to be geometry.</summary>
        private static void InitRendererGeometry()
        {
            var corners = new List<Vector3>();
            for (int x = -1; x <= 1; x += 2)
                for (int y = -1; y <= 1; y += 2)
                    for (int z = -1; z <= 1; z += 2)
                        corners.Add(new Vector3(x, y, z));

            foreach (var field in typeof(SharpRenderer).GetFields(BindingFlags.Public | BindingFlags.Static))
            {
                if (!field.FieldType.IsGenericType
                    || field.FieldType.GetGenericTypeDefinition() != typeof(List<>)
                    || field.GetValue(null) != null)
                    continue;

                object fill = field.FieldType == typeof(List<Vector3>)
                    ? new List<Vector3>(corners)
                    : Activator.CreateInstance(field.FieldType);
                field.SetValue(null, fill);
            }
        }

        private static string JsonArray(IEnumerable<string> items)
        {
            var sb = new StringBuilder("[");
            bool first = true;
            foreach (string item in items)
            {
                if (!first)
                    sb.Append(',');
                first = false;
                sb.Append('"').Append(Json(item)).Append('"');
            }
            return sb.Append(']').ToString();
        }

        /// <summary>ASCII-only JSON string, so the reader never has to guess an encoding.</summary>
        private static string Json(string s)
        {
            var sb = new StringBuilder(s.Length + 8);
            foreach (char c in s)
            {
                if (c == '\\' || c == '"')
                    sb.Append('\\').Append(c);
                else if (c < 0x20 || c > 0x7e)
                    sb.Append("\\u").Append(((int)c).ToString("x4"));
                else
                    sb.Append(c);
            }
            return sb.ToString();
        }
    }
}
