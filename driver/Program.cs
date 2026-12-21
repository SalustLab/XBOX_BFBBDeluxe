using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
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
    /// when it cannot detect the platform or the game (ArchiveEditorFunctions.cs:180,
    /// :184 - ChooseGame / ChoosePlatformDialog, which the headless patch makes throw),
    /// and Save() reports failure by showing one (:315, IP's MessageBox, suppressed).
    /// Whatever still escapes, a bad archive cannot outlive its own process.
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
            string soundDir = null;
            string geomDir = null;
            string csnDir = null;
            string textDir = null;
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
                    case "--sound":
                        if (++i >= args.Length) { Console.Error.WriteLine("--sound needs a value"); return ExitFatal; }
                        soundDir = args[i];
                        break;
                    case "--geom":
                        if (++i >= args.Length) { Console.Error.WriteLine("--geom needs a value"); return ExitFatal; }
                        geomDir = args[i];
                        break;
                    case "--csn":
                        if (++i >= args.Length) { Console.Error.WriteLine("--csn needs a value"); return ExitFatal; }
                        csnDir = args[i];
                        break;
                    case "--text":
                        if (++i >= args.Length) { Console.Error.WriteLine("--text needs a value"); return ExitFatal; }
                        textDir = args[i];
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
                                        + "[--rwtx <dir>] [--sound <dir>] [--geom <dir>] [--csn <dir>] [--text <dir>] [--dry-run]");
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
                    LoadOverrides("--rwtx", rwtxDir, inPath, archive);
                if (soundDir != null)
                    LoadOverrides("--sound", soundDir, inPath, archive);
                if (geomDir != null)
                    LoadOverrides("--geom", geomDir, inPath, archive);
                if (csnDir != null)
                    LoadOverrides("--csn", csnDir, inPath, archive);
                if (textDir != null)
                    LoadOverrides("--text", textDir, inPath, archive);

                // OpenFile detects the source platform, game and endianness from the
                // file itself (:166-185). The target is set afterwards, so the payload
                // is parsed Big-endian and written Little-endian.
                archive.OpenFile(inPath, false, Platform.Unknown);

                archive.platform = Platform.Xbox;
                archive.game = Game.BFBB;
                archive.SetXboxHeader();
                archive.CollectLeftover();
                archive.CheckBuildable();

                // The dictionary's count - what Save() writes. Assets absent from every
                // layer never enter it, and duplicate ids collapse; `hport verify`
                // checks the output against the source's own index for exactly that.
                fields.Add("\"assets\":" + archive.AssetCount);
                // rwtx_overrides counts every transcode substituted into this archive,
                // --rwtx, --sound, --geom, --csn and --text together (the name predates them); hport
                // checks it against the rows every index holds for this archive. Leftover counts
                // the unconvertible assets that remain - no retail twin is ever
                // substituted for one.
                fields.Add("\"rwtx_overrides\":" + archive.Substituted.Count);
                fields.Add("\"leftover_occurrences\":" + archive.Leftover.Count);
                fields.Add("\"leftover\":" + JsonArray(archive.Leftover));
                fields.Add("\"generic\":" + JsonArray(archive.Generic));
                fields.Add("\"fallbacks\":" + JsonArray(archive.Fallbacks));
                fields.Add("\"parse_errors\":" + JsonArray(archive.ParseErrors));
                fields.Add("\"build_errors\":" + JsonArray(archive.BuildErrors));
                if (archive.FirstTrace != null)
                    fields.Add("\"trace\":\"" + Json(archive.FirstTrace) + "\"");
                // The last dialog OpenFile raised, suppressed: normally IP's own list of
                // the assets that loaded with errors (:224), the build-test demotions
                // included - the one place IP names those. Not a failure by itself.
                if (IndustrialPark.MessageBox.LastMessage != null)
                    fields.Add("\"load_message\":\"" + Json(IndustrialPark.MessageBox.LastMessage) + "\"");

                if (archive.BuildErrors.Count > 0)
                    throw new InvalidDataException(archive.BuildErrors[0]);
                if (dryRun)
                {
                    fields.Add("\"out_bytes\":null");
                }
                else
                {
                    // Save() reports a failed write - WriteAllBytes included - by showing
                    // a dialog (:315), and that dialog is suppressed here, so silence is
                    // not success. LastMessage is cleared first because OpenFile shows
                    // dialogs too (load_message above); after Save(), a non-null one is
                    // the failure. FileInfo.Length throws if no file was written at all.
                    IndustrialPark.MessageBox.LastMessage = null;
                    archive.Save(outPath);
                    if (IndustrialPark.MessageBox.LastMessage != null)
                        throw new IOException("Save() failed: "
                            + IndustrialPark.MessageBox.LastMessage);
                    fields.Add("\"out_bytes\":" + new FileInfo(outPath).Length);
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

        /// <summary>Load an `hport rwtx --emit` or `hport sound --emit` index for this
        /// archive only. Both write the same three columns into one dictionary: the ids
        /// cannot collide, because an assetID is unique within an archive (F15).
        ///
        /// index.tsv is "mod_rel \t asset_id \t payload", with rel relative to MOD_ROOT
        /// and mod_rel written with forward slashes; asset_id is decimal, and it is the
        /// key - a name is not unique inside an archive. The driver is handed --in as an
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
        private static void LoadOverrides(string flag, string dir, string inPath,
                                          HeadlessArchive archive)
        {
            string index = Path.Combine(dir, "index.tsv");
            if (!File.Exists(index))
                throw new FileNotFoundException(flag + " has no index.tsv: " + index);

            string normalized = inPath.Replace('\\', '/');
            foreach (string line in File.ReadLines(index))
            {
                string[] parts = line.Split('\t');
                if (parts.Length != 3 || parts[0] == "mod_rel")
                    continue;
                if (!normalized.EndsWith("/" + parts[0], StringComparison.Ordinal))
                    continue;
                uint id = uint.Parse(parts[1]);
                archive.RwtxOverrides[id] = File.ReadAllBytes(Path.Combine(dir, parts[2]));
                archive.OverrideFlag[id] = flag;
            }
        }

        /// <summary>SharpRenderer's static placeholder geometry is built by its device
        /// setup, which headless never runs. Asset classes read those fields directly to
        /// size a bounding box (EntityAsset.cs:285, AssetCAM.cs:318, AssetMRKR.cs:74), so
        /// while they are null every asset of that kind throws in its constructor. A
        /// bounding box is render metadata and is never serialized, so a stand-in shape
        /// (the corners of a cube) is the honest value - it does not reach the output.
        ///
        /// The Triangle lists are the same problem in a different dress: they are the
        /// triangleSource of every Dyna type (DynaPointer.cs:88 and its neighbours), and
        /// RenderableDynaBase.CreateBoundingBox() dereferences it at :65 with no null
        /// guard - so a null cubeTriangles throws in the constructor and the asset falls
        /// back to raw GameCube bytes. They get an empty list, not a shape.
        ///
        /// The twelve fields are exactly the vendor's own headless precedent
        /// (ArchiveEditor.cs:21-32); the vendor is pinned, so the list cannot drift.</summary>
        private static void InitRendererGeometry()
        {
            var corners = new List<Vector3>();
            for (int x = -1; x <= 1; x += 2)
                for (int y = -1; y <= 1; y += 2)
                    for (int z = -1; z <= 1; z += 2)
                        corners.Add(new Vector3(x, y, z));

            SharpRenderer.cubeVertices = new List<Vector3>(corners);
            SharpRenderer.cylinderVertices = new List<Vector3>(corners);
            SharpRenderer.pyramidVertices = new List<Vector3>(corners);
            SharpRenderer.sphereVertices = new List<Vector3>(corners);
            SharpRenderer.planeVertices = new List<Vector3>(corners);
            SharpRenderer.torusVertices = new List<Vector3>(corners);
            SharpRenderer.cubeTriangles = new List<IndustrialPark.Models.Triangle>();
            SharpRenderer.cylinderTriangles = new List<IndustrialPark.Models.Triangle>();
            SharpRenderer.pyramidTriangles = new List<IndustrialPark.Models.Triangle>();
            SharpRenderer.sphereTriangles = new List<IndustrialPark.Models.Triangle>();
            SharpRenderer.planeTriangles = new List<IndustrialPark.Models.Triangle>();
            SharpRenderer.torusTriangles = new List<IndustrialPark.Models.Triangle>();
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
